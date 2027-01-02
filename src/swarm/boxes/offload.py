"""Host load, box choice and the box job path: when a brief goes to a box, which box slot it takes, and how its job, reports and result move. The runner module arrives through configure(); the box providers and job machinery are called directly."""
import logging
import base64, contextlib, functools, json, os, pathlib, re, shlex, shutil, subprocess, sys, tempfile, threading, time, urllib.request
from swarm.core import config as _config, history, pools, secrets as _secrets, settings, tools
from swarm.core.execute import CommitError
from swarm.core.brief import options, parse_headers, without_retry_note
from swarm.core.paths import fit_id
from swarm.core.contexts import BoxContext
from . import agent37, job, mirror, outputs, providers
from .outputs import _tar_has_secret
from .pins import HOST_SAID, REF_READS, _REF_GLOB_CARRY, _live_words, _negated, allowed_text, box_brief, box_report, box_ships_report, done_reports_named, host_file_brief, host_need, host_pin, kind_prefix, live_file_named, named_mentions, pin_text, read_only_job, same_path_brief, ship_over, write_ok, write_targets
_run = None
HOST, BOX_LEFT, BOXED, BOX_FAILS = set(), {}, {}, {}
BOX_DELETE = {}   # open box id -> its provider's delete(did), for a cancel
BOX_WAIT = {}   # job id -> when its hold for a box began; after sandbox.box_wait_s it runs on the host
BOX_FULL = {}   # job id -> (wait start, wait until) for a full-server hold: one note and one backoff per window
SSH_DIDS = set()
OWN = ("snapshot", "upload size", "bad paths", "uv bootstrap", "Expecting value", "pathspec", "JSONDecode")
def configure(run_module=None):
    global _run
    if run_module is None: return
    _run = run_module
    HOST.clear(); BOX_LEFT.clear(); BOXED.clear(); BOX_FAILS.clear(); BOX_WAIT.clear(); BOX_FULL.clear(); SSH_DIDS.clear(); BOX_DELETE.clear()
    A37_SLOTS.__init__()
def ssh_did(did): return did in SSH_DIDS
def stop_box(did):
    """Stop and remove a box now on cancel: the open provider's delete when it has one, else the built-in by id kind."""
    fn = BOX_DELETE.get(did)
    if fn: return fn(did)
    if str(did).startswith("swarm-"):
        found = providers.load()[0]
        if "docker" in found and found["docker"].delete: return found["docker"].delete(did)
    if ssh_did(did): return _run.sandbox_ssh.delete(did)
    return _run.sandbox_a37.delete(did)
def _scrub_box_error(task, err): return outputs.scrub_box_error(task, err, _run.scrub)
def _sched(key): return settings.get(f"schedule.{key}", {"schedule": _run.S})
def host_reserved():
    n, most = 0, min(int(_sched("host_reserve")), _run.host_jobs_max() - 1)
    for f in _run.QUEUE.glob("*.md"):
        if n >= most: break
        try: n += f.stem not in _run.unpinned and bool(re.search(r"(?m)^where:\s*host\s*$", f.read_text()[:600]))
        except OSError: pass
    return max(0, n)
def host_slot(lane, tid, only=False, floor=False):
    held = _run.host_hold(lane) and not _run.devin_floor(lane, own=1)
    if held and not floor: return False
    keep = 0 if only or floor else host_reserved()
    with pools.lock:
        if len(HOST) >= _run.host_jobs_max() - keep or (held and not _run.host_floor()): return False
        HOST.add(tid); return True
def _why(kind, text="", line=1):
    return {"kind": kind, "text": str(text or "")[:200], "line": line}
_HOST_ONLY_CACHE = {}
HOST_ONLY_TTL = 10

def _host_only_key(tid, opts, cwd, body, lane=None):
    try: ver = _run.routing.version()
    except Exception: ver = ""
    return (tid, cwd, body, tuple(sorted((opts or {}).items())), BOX_FAILS.get(tid, 0), ver, lane, id(mirror.manifest), mirror.manifest_epoch())

def host_only_reason(tid, opts, cwd="", body="", lane=None):
    """Why no box can run this brief: {kind, text, line}, or None. The one function host_only, add and show all ask."""
    key = _host_only_key(tid, opts, cwd, body, lane); now = time.time()
    hit = _HOST_ONLY_CACHE.get(key)
    if hit and 0 <= now - hit[0] < HOST_ONLY_TTL: return dict(hit[1]) if hit[1] else None
    val = _host_only_reason(tid, opts, cwd, body, lane)
    if len(_HOST_ONLY_CACHE) > 2000: _HOST_ONLY_CACHE.clear()
    _HOST_ONLY_CACHE[key] = (now, val)
    return val

def _host_only_reason(tid, opts, cwd="", body="", lane=None):
    opts = opts or {}
    line = lambda m: (body or "").count("\n", 0, m.start()) + 1 if m else 1
    if opts.get("session"):
        m = re.search(r"(?im)^session:.*$", body or "")
        return _why("crss session", opts.get("session"), line(m))
    m = re.search(r"(?im)^host_why:[ \t]*(.*)$", body or "")
    if opts.get("host_why") or m:
        return _why("host_why", (m and m.group(1).strip()) or opts.get("host_why") or (m and m.group(0)), line(m))
    if opts.get("where") == "host":
        m = re.search(r"(?im)^where:[ \t]*host[ \t]*$", body or "")
        if not (cwd and os.path.isdir(cwd) and not host_need(tid, cwd, body, opts, lane)):   # the claim drops a pin host_need cannot name
            return _why("pinned where:host", m.group(0) if m else "where: host", line(m))
    if BOX_FAILS.get(tid, 0) >= 2: return _why("box fallback", "2 box failures")
    r = host_pin({"id": tid, "cwd": cwd, "brief": body, "opts": opts}, None, None, lane)
    if r is not None:
        if opts.get("where") in ("sandbox", "sandbox-or-local") and r.get("kind") == "brief names a live file": return None   # an explicit box ask clears a live-file pin only: other host-only reasons still hold
        return r
    return None
def host_only(tid, opts, cwd="", body="", lane=None):
    """True when no box can run this brief: the claim, the start and the status counts all ask here."""
    hit = _HOST_ONLY_CACHE.get(_host_only_key(tid, opts, cwd, body, lane)); now = time.time()
    if hit and 0 <= now - hit[0] < HOST_ONLY_TTL: return hit[1] is not None
    return host_only_reason(tid, opts, cwd, body, lane) is not None
def host_why_line(reason):
    """One line for `swarm add` and `swarm show`: the reason, the line and the matched text."""
    return f"host only: {reason['kind']} (line {reason['line']}: {reason['text']})" if reason else ""
def host_wait(tid, opts, cwd="", body="", lane=None):
    """Host-only work stays queued by the same limits its start checks: claimed and given back, it would sit out a growing cooldown while newer briefs pass it. An API lane's one prompt takes no host slot, so it never waits."""
    if not opts.get("session") and not tools.of(pools.R["lanes"].get(lane) or {}).checkout: return False
    return host_only(tid, opts, cwd, body, lane) and ((_run.busy[0] and not _run.host_floor()) or _run.host_full() or not _run.host_mem_ok(settings.get("limits.job_mem_max", pools.R), 1))
def job_slice():
    pct = int(_sched("host_cpu_pct")) or (os.cpu_count() or 1) * 50
    try: r = subprocess.run(["systemctl", "--user", "set-property", "--runtime", _run.JOB_SLICE, f"CPUQuota={pct}%"], capture_output=True, text=True)
    except OSError as e: return _run.note("host", "-", "job CPU ceiling not set", str(e)[:160])   # no systemctl: jobs then say what is missing themselves
    if r.returncode: _run.note("host", "-", "job CPU ceiling not set", r.stderr.strip()[:160])
_TEST_FILE = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)*test_[\w.*-]+\.py\b")
_TEST_GLOB = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)*test_\*\.py\b")
_BIG_SUITE = re.compile(r"(?i)\b(?:whole|entire|full)\s+(?:test\s+)?suite\b|\ball\s+(?:the\s+)?tests\b|\bevery\s+test\b")
_RUN_TESTS = re.compile(r"(?i)\b(?:run|running|rerun|execute)\s+(?:the\s+)?(?:tests|test\s+suite)\b(?![/_-]|\.\w)")
_BARE_PYTEST = re.compile(r"(?i)\b(?:python3?\s+-m\s+pytest|(?:uv\s+run(?:\s+--\S+)*\s+)?pytest)\b")
_HOST_TESTS = re.compile(r"(?i)\b(?:run|running|rerun|execute)\s+(?:the\s+)?(?:repo(?:'s|s)?|repository(?:'s|s)?|project(?:'s|s)?|codebase(?:'s|s)?|suite(?:'s)?|whole\s+(?:repo|project|codebase|repository)(?:'s)?)\s+(?:unit\s+|regression\s+|integration\s+|whole\s+|full\s+)?tests?\b(?![/_-]|\.\w)|\b(?:run|running|rerun|execute)\s+(?:the\s+)?(?:[\w-]+\s+){0,2}?tests?\s+(?:of|for|in)\s+(?:the\s+)?(?:repo(?:'s|s)?|repository(?:'s|s)?|project(?:'s|s)?|codebase(?:'s|s)?)\b(?![/_-]|\.\w)")
_HEAVY_RENDER = re.compile(r"(?i)\b(?:ffmpeg|swiftshader|chrome-headless|headless\s+(?:chrome|chromium)|playwright|puppeteer)\b|\brender(?:ing|s)?\s+(?:the\s+|a\s+|an\s+)?(?:film|video|animation|frames?|mp4|webm|clip)\b|\b(?:film|video|animation|frames?|mp4|webm|clip)\s+render(?:ing)?\b")
_HEAVY_COMPUTE = re.compile(r"(?i)\b(?:torch|pytorch|tensorflow|cuda|whisper|chatterbox|comfyui|ollama|diffusers)\b|\bstable[- ]diffusion\b|\b(?:voice|speech|audio)\s+(?:synthesis|generation|cloning|clone|render(?:ing)?)\b|\b(?:synthesi[sz]e|generate|render|clone)\s+(?:the\s+|a\s+)?(?:voice|speech|audio|narration|mp3|wav)\b|\bfine-?tun(?:e|ing)\s+(?:a\s+|the\s+)?(?:model|network|diffusion|classifier|checkpoint)\b|\b(?:model|diffusion)\s+training\b|\btrain(?:ing)?\s+(?:a\s+|the\s+)?(?:model|checkpoint|network|diffusion|classifier)\b")
_PYTEST_WITH_FILE = re.compile(r"(?i)\b(?:python3?\s+-m\s+pytest|(?:uv\s+run(?:\s+--\S+)*\s+)?pytest)\b(?:\s+--?[\w-]+(?:\s*=\S+)?)*(?:\s+(?:on|in|for|with|of)\s+)?\s*((?:[\w.-]+/)*test_[\w.-]*\.py)")
_FULL_PYTEST = re.compile(r"(?i)\b(?:full|whole|entire)\s+pytest\b")
def _pytest_command(text, m):
    """A pytest mention that asks to run pytest itself: a run verb before it, a uv/python -m prefix, or pytest opening a clause on a command tail."""
    before = re.split(r"[.;\n!?]", text[:m.start()])[-1][-40:]
    if re.search(r"(?i)\b(?:run|running|rerun|execute|invoke)\s+(?:[\w-]+\s+){0,3}$", before): return True
    if m.group(0).lstrip().startswith(("uv", "python")): return True
    if before.strip(): return False
    after = text[m.end():].lstrip()
    return not after or after[0] in "-.;,)!?>" or after.startswith(("\n",))
def brief_heavy(task):
    text = without_retry_note((task or {}).get("brief") or "")
    files = {m.group(0).rsplit("/", 1)[-1] for m in _TEST_FILE.finditer(text) if not _negated(text, m.start())}
    if len(files) > 1 or any(not _negated(text, m.start()) for m in _BIG_SUITE.finditer(text)): return "big brief"
    if any(not _negated(text, m.start()) for m in _TEST_GLOB.finditer(text)): return "big brief"
    untargeted = [m for m in _BARE_PYTEST.finditer(text) if not _negated(text, m.start()) and not _PYTEST_WITH_FILE.match(text, m.start()) and _pytest_command(text, m)]
    if any(not _negated(text, m.start()) for m in _FULL_PYTEST.finditer(text)) or untargeted: return "big brief"
    if not files and any(not _negated(text, m.start()) for rx in (_RUN_TESTS, _BARE_PYTEST) for m in rx.finditer(text)): return "big brief"
    if any(not _negated(text, m.start()) for m in _HOST_TESTS.finditer(text)): return "host tests"
    if any(not _negated(text, m.start()) for m in _HEAVY_RENDER.finditer(text)): return "heavy render"
    if any(not _negated(text, m.start()) for m in _HEAVY_COMPUTE.finditer(text)): return "heavy compute"
    return ""
def heavy(lane, task, tree):
    if tree and tree[1]:
        out = _run.git(tree[1], "ls-tree", "-r", "-l", "HEAD") or ""
        if sum(int(c[3]) for c in (l.split() for l in out.splitlines()) if len(c) > 3 and c[3].isdigit()) > (settings.get("tick.offload_big_bytes", pools.R) or _run.HEAVY_BYTES): return "big repo"
    if task and (why := brief_heavy(task)): return why
    limit = settings.get("tick.offload_heavy_s", pools.R)
    if limit > 0 and task and (tid := _run.base(str(task.get("id", "")))):
        if any(len(c) > 5 and _run.base(c[2]) == tid and c[5].endswith("s") and c[5][:-1].isdigit() and int(c[5][:-1]) >= limit for c in _run.status_rows()):
            return "long brief"
    return ""
def _registry():
    return providers.load()[0]
def _draining_restart():
    return bool(_run and getattr(_run, "draining", lambda: "")() == "restart")
def _open_ok(p):
    fn = getattr(p, "open_ok", None)
    return bool((fn or p.available)())
def _configured(p):
    fn = getattr(p, "configured", None)
    return bool(fn()) if fn else True
def boxes_configured():
    """True when some box backend is configured, even if it is unreachable right now."""
    found, names = _registry(), set(provider_names())
    return any(p.OFFLOAD and (n in names or getattr(p, "BUILTIN", False)) and _configured(p) for n, p in found.items())
def a37_only(task, tree):
    """A brief the SSH box may not run: only Agent37 (when configured and available) can take it."""
    if not task: return False
    bp, opts = getattr(_run, "brief_private", None), task.get("opts") or {}
    private = bp(task.get("brief", ""), opts, task.get("id", "")) if bp else opts.get("privacy") == "private"
    ssh = getattr(_run, "sandbox_ssh", None)
    cwd = task.get("cwd") or (tree and tree[1])
    if cwd and hasattr(_run, "public_brief") and not _run.public_brief(cwd, task.get("brief", ""), opts, task.get("id", "")): return True
    return bool(private or (tree and tree[1] and ssh and not ssh.allowed(tree[1])))
def ssh_admit_why():
    """The reason the ssh box does not admit a job: full by load with the numbers, unreachable, or no reading."""
    ssh = getattr(_run, "sandbox_ssh", None)
    return ssh.admit_why() if ssh is not None and hasattr(ssh, "admit_why") else "ssh box unavailable"
def ssh_down():
    """The unreachable-box reason for a status line, else ""."""
    down = getattr(getattr(_run, "sandbox_ssh", None), "cached_down", None)
    return down() if down else ""
def agent37_open():
    p = _registry().get("agent37")
    if p is None or not hasattr(p, "open_ok"):
        return time.time() >= pools.paused.get("agent37", 0) and agent37.available()
    return _open_ok(p)
def no_box_answers():
    """True when a box backend is configured and none of them answers: waiting for one would only delay the job."""
    found, names = _registry(), set(provider_names())
    live = [p for n, p in found.items() if p.OFFLOAD and (n in names or getattr(p, "BUILTIN", False)) and _configured(p)]
    if not live: return False
    restart = _draining_restart()
    return not any(_open_ok(p) and (not restart or p.SURVIVES_RESTART) for p in live)
def heavy_host_hold(lane, task, tree):
    """True when a heavy brief can go to a configured box but no slot is free: starting it inside the host job's memory cap gets it SIGKILLed and reads as oom. The wait ends after sandbox.box_wait_s, so a box that stays full never holds a brief for good; boxes that do not answer are not waited for."""
    if task.get("opts", {}).get("where") == "host" or task.get("box_only") or task.get("box_id") or task.get("ssh_only"): return False
    if not tools.of(pools.R["lanes"].get(lane) or {}).checkout: return False   # one prompt to a remote API: no local agent, no cgroup cap to hit
    if BOX_FAILS.get(task["id"], 0) >= 2: return False   # two failed boxes fall back to the host, as documented
    only = a37_only(task, tree)
    if only:
        own = _own_providers(private=True)
        a37 = agent37_open()
        taken = not a37 and not own
        free = not taken and ((a37 and A37_SLOTS.free()) or any(p.slot_free() for p in own)
                              or (ssh_open() and ssh_first(lane, task, tree)))
    else: taken, free = False, box_slot_free(lane)
    if taken or free or not boxes_configured(): BOX_WAIT.pop(task["id"], None); return False   # a slot is free, or there is no box backend to wait for
    if box_block_reason(lane) or no_box_answers(): return False
    if host_file_brief(task, tree, None, lane) or (not mirror.lane_may(lane) and same_path_brief(task, tree, None, lane)): return False   # this brief can never run on a box
    return bool(heavy(lane, task, tree)) and time.time() - BOX_WAIT.setdefault(task["id"], time.time()) < settings.get("sandbox.box_wait_s", pools.R)
def ssh_open():
    """The SSH box may take a new job, also while a restart waits: the next runner adopts it."""
    p = _registry().get("ssh")
    if p is not None and hasattr(p, "open_ok"): return _open_ok(p)
    return _run.sandbox_ssh.available()
def ssh_only_task(task): return bool(task and (task.get("ssh_only") or (task.get("opts") or {}).get("ssh_only")))
def ssh_admit(task=None):
    """The SSH box admits a job now: a load reading with headroom, or a reachable server with a free slot above the load ceiling (the same test the ssh provider's ready() uses). An ssh_only brief gets only the reservation's own test (available), else it is claimed and then bounces."""
    return _run.sandbox_ssh.available() or (not ssh_only_task(task) and _run.sandbox_ssh.takes_new_job())
def box_available():
    """Some box provider can take a job now."""
    found, restart = _registry(), _draining_restart()
    for n in dict.fromkeys(provider_names()):
        p = found.get(n)
        if p and p.OFFLOAD and _open_ok(p) and (not restart or p.SURVIVES_RESTART): return True
    return False
def other_box_open(lane, task, tree, limited):
    """True when another box provider can take this lane now: the job goes there instead of holding the lane."""
    found, restart = _registry(), _draining_restart()
    for n in dict.fromkeys(provider_names()):
        if n == limited: continue
        p = found.get(n)
        if not p or not p.OFFLOAD or (restart and not p.SURVIVES_RESTART): continue
        if n == "ssh":   # SSH has lane, repo and private-work rules of its own
            if bool(tree) and not pools.box_limited(lane, "ssh") and ssh_may(lane, task, tree): return True
        elif not pools.box_limited(lane, n) and _open_ok(p) and (p.PRIVATE or not a37_only(task, tree)): return True
    return False
def box_free_limit(lane, task, tree, box, line):
    """A free usage limit seen on a box: each provider has its own address, so its own allowance. Limit that provider for this lane; True when the job can go to another."""
    if not line: return False
    pools.limit_box(lane, box, pools.free_reset(line) - time.time())
    return not (task.get("ssh_only") or (task.get("opts") or {}).get("ssh_only")) and other_box_open(lane, task, tree, box)
def box_slot_free(lane=None):
    found, restart = _registry(), _draining_restart()
    for n in dict.fromkeys(provider_names()):
        p = found.get(n)
        if not p or not p.OFFLOAD or (restart and not p.SURVIVES_RESTART): continue
        if lane and pools.box_limited(lane, n): continue
        if _open_ok(p) and (A37_SLOTS.free() if n == "agent37" else p.slot_free()): return True
    return False
def offload_why(lane, task=None, tree=None):
    if box_block_reason(lane) or not box_available(): return ""
    if task and task.get("cwd") and not box_candidate(lane, task, tree): return ""
    if task and (host_file_brief(task, tree, None, lane) or (not mirror.lane_may(lane) and same_path_brief(task, tree, None, lane))): return ""
    if _run.draining() == "restart":
        if task and same_path_brief(task, tree, None, lane): return ""
        if task and (task.get("opts") or {}).get("ssh_only"):
            return "ssh slot free" if ssh_first(lane, task, tree) else ""
        return "restart drain"   # no new host or grouped starts: the restart would have to wait for them
    if pools.R["lanes"].get(lane, {}).get("boxes_only"): return "boxes-only lane"
    limit = settings.get("tick.offload_load", pools.R)
    if limit < 0: limit = (os.cpu_count() or 1) * float(settings.get("tick.offload_load_frac", pools.R))
    if os.getloadavg()[0] > limit: return "load"
    if len(HOST) >= min(settings.get("tick.offload_jobs", pools.R), _run.host_jobs_max()): return "host jobs"
    if (task and pools.box_limited(lane, "ssh") and "agent37" in provider_names()
            and not (task.get("ssh_only") or (task.get("opts") or {}).get("ssh_only"))
            and not pools.box_limited(lane, "agent37") and agent37_open() and A37_SLOTS.free()): return "ssh box limited"
    if not task: return ""
    if ssh_only_task(task): return "ssh slot free" if ssh_first(lane, task, tree) else ""
    return heavy(lane, task, tree) or ("ssh slot free" if ssh_first(lane, task, tree) else "box slot free")
class SshBusy(Exception): """A job sent to the box only for its free slot found it taken or unreachable: it stays on the host."""
def ssh_first(lane, task, tree):
    """The flat-cost SSH box has a free slot and this lane may run there."""
    ssh = _run.sandbox_ssh
    if "ssh" not in provider_names() or lane not in pools.LANES or box_block_reason(lane) or pools.box_limited(lane, "ssh") or not (ssh_admit(task) and ssh.slot_free()): return False
    path = (tree[1] if tree and len(tree) > 1 else "") or (task or {}).get("cwd") or ""
    if not path: return False
    ok = bool(ssh.allowed(path))
    if not ok and task and not _run.repo_path(task.get("cwd") or "", "--show-toplevel"):
        ok = not host_file_brief(task, tree, None, lane) and not ssh.denied(path)
    return ok and box_private_ok(lane, task)
def box_private_ok(lane, task):
    """A private brief may run on the SSH box only when its lane may read private code (the box is our own server)."""
    return mirror.lane_may(lane) or not _run.brief_private(task.get("brief", ""), task.get("opts") or {}, task.get("id", ""))
def box_guards(lane):
    if box_block_reason(lane): return False
    if tools.of(pools.R["lanes"][lane]).box_login:
        return "ssh" in provider_names() and ssh_open() and _run.sandbox_ssh.slot_free() and not pools.box_limited(lane, "ssh")
    return box_available() and box_slot_free(lane)


def box_candidate(lane, task, tree=None):
    """Can a configured provider take this specific brief before we move it out of queue?"""
    cwd, tid, opts = task["cwd"], task["id"], task.get("opts") or {}
    body = task.get("brief", "")
    if box_block_reason(lane) or _run.host_only(tid, opts, cwd, body, lane): return False
    if pools.LANES[lane][2] and _run.public_start_reason(tid, cwd, body, opts): return False
    if not tree and (top := _run.repo_path(cwd, "--show-toplevel")): tree = (top, top, None, None)
    if host_file_brief(task, tree, None, lane): return False
    same = same_path_brief(task, tree, None, lane)
    if same and not mirror.lane_may(lane): return False
    names = provider_names()
    if "ssh" in names and ssh_first(lane, task, tree): return True
    if not tree or same or task.get("ssh_only") or opts.get("ssh_only") or tools.of(pools.R["lanes"][lane]).box_login:
        return False
    if "agent37" in names and agent37_open() and not pools.box_limited(lane, "agent37") and A37_SLOTS.free(): return True
    return any(p.slot_free() for p in _own_providers(private=a37_only(task, tree)) if not pools.box_limited(lane, p.name))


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
    why = offload_why(lane, task, (top, top, None, None) if top else None)
    if not why:
        if task: give_back(task, lane, cool)
        return None
    task["box_only"] = True; task["ssh_only"] = why == "ssh slot free"; return task
def host_busy():
    low_mem = not mem_ok(); load = os.getloadavg()[0]; high, low = _run.load_limits()
    stop = load > high or low_mem
    with pools.lock:
        held = stop or (_run.busy[0] and load > low)
        if held != _run.busy[0]:
            _run.busy[0] = held
            _run.note("host", "-", ("start hold: low memory" if low_mem else "start hold: high load") if held else "load ok, starts resumed", f"load {load:.0f}")
    return held
def live_ok(lane):
    f = _run.ROOT / "live" / lane
    return f.exists() and time.time() - f.stat().st_mtime < 2400
def devin_ok(lane="devin"):
    """The plan behind a lane whose tool has one (Tool.plan_stop) is not used up. The plan's meter row, live file and windows go by the tool's name."""
    L = pools.R["lanes"].get(lane) or {}; now = time.time(); tool = tools.of(L if L else lane); plan = tool.name
    if live_ok(plan) or live_ok(lane): return True
    marker = tool.quota_marker(L, ""); windows = _run.lane_windows(plan, pools.R["lanes"].get(plan))
    try: at = float(json.loads((_run.ROOT / marker).read_text()).get("at") or 0)
    except (OSError, ValueError, TypeError): at = 0
    if at:
        if now < _run.routing.next_window_reset(next((w for w in windows if w["kind"] == "daily"), {"kind": "daily", "resets": "rolling"}), at): return False
        try: (_run.ROOT / marker).unlink()
        except OSError: pass
        return True
    if str(L.get("model") or "").startswith(tuple(settings.lane(L, "free_models"))): return True
    try: lines = [l for l in (_run.ROOT / "METERS.md").read_text().splitlines() if l.startswith(plan + " ")]
    except OSError: return True
    if not lines: return True
    m = _run.meter_line(lines[-1], now)
    if m is None or _run.meter_stale(m, now, windows): return True
    if tool.plan_out(m["line"]): return False
    daily = m["used"].get("daily"); return daily is None or daily < settings.get("tick.devin_stop_pct", pools.R)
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
        return max(0, int(settings.get("agent37.pool_max", pools.R)))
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
                        self.seq += 1; me = (0 if urgent else 1, self.seq); self.waiters.append(me); self.cv.notify_all()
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
    for rel in (task.get("box_writes") or {}).values():
        drs_ok(f"mkdir -p \"$HOME\"/{shlex.quote(os.path.dirname(rel))} 2>&1 && echo '<<<ok>>>' || echo \"<<<no $(id -un)>>>\"", "mkdir", rel)
    for hp in files:
        try: data = pathlib.Path(hp).read_bytes()
        except OSError as e: raise RuntimeError(f"done report unreadable: {hp}: {e}") from None
        dst = box_report(hp); q, qd = shlex.quote(dst), shlex.quote(os.path.dirname(dst)); bn = os.path.basename(hp)
        drs_ok(f"mkdir -p {qd} 2>&1 && echo '<<<ok>>>' || echo \"<<<no $(id -un)>>>\"", "mkdir", bn)
        if not backend.put(did, dst, data): raise RuntimeError(f"done report did not reach the box: upload: {bn}")
        if task.get("box_files") is None and hp in str((task.get("opts") or {}).get("run") or ""):
            drs_ok(f"! mountpoint -q {shlex.quote(str(pathlib.Path.home()))} && mkdir -p {shlex.quote(os.path.dirname(hp))} 2>&1 && cp {q} {shlex.quote(hp)} && echo '<<<ok>>>' || echo '<<<no>>>'", "run: names a path this box cannot hold", bn)
def _put_key(did, backend=agent37):
    if not backend.put(did, agent37.KEY_FILE, _run.api_key().encode()): raise RuntimeError("the model key did not reach the box")
PROBE_WAIT_S, PROBE_TRIES = 20, 10   # looks at a box whose job outlived its runner: a busy box may not answer for minutes, and giving up runs the job twice
def _box_file(tid): return _run.ROOT / "live" / f"{tid}.box.json"
def _box_meta(lane, task, did, t0, prov):
    return dict(lane=lane, did=did, t0=t0, t_start=task.get("t_start") or t0, model=task.get("model_eff"), variant=task.get("variant_eff"), start=task.get("start"), box_only=bool(task.get("box_only")), tier=int(task.get("_tier", 0) or 0), scratch=bool(task.get("_scan_tree")), job_tmp=str(task.get("_job_tmp") or ""), prov=prov)

def _write_box(tid, rec):
    p = _box_file(tid); p.parent.mkdir(exist_ok=True); tmp = p.with_suffix(".tmp"); tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f: json.dump(rec, f)
    os.replace(tmp, p)

def _save_box_setup(lane, task, did, t0, prov="agent37"):
    """Record a box the moment it is leased, while its long setup still has no run state to attach to."""
    if pools.STOPPING[0]: raise RuntimeError("runner is stopping")
    _write_box(task["id"], dict(_box_meta(lane, task, did, t0, prov), setup=True))

def _save_box(lane, task, did, t0, st, prov="agent37"):
    """Record the detached box job the moment before it starts, so the next runner finds it; no key and no command goes in.
    A grouped run keeps one record per group under its primary id; group.order is the execution order and current the member just launched."""
    if pools.STOPPING[0]: raise RuntimeError("runner is stopping")
    run = st["run"]
    if isinstance(run.get("ignore"), (set, tuple, frozenset)): run = {**run, "ignore": sorted(str(x) for x in run["ignore"])}
    st["run"] = {**run, "installed": _run.scrub(run["installed"])}
    rec = dict(st, **_box_meta(lane, task, did, t0, prov))
    grp = task.get("group") if isinstance(task, dict) else None
    if grp:
        ids = [str(x.get("id")) for x in grp if isinstance(x, dict) and x.get("id")]
        rec["group"] = {"id": str(task["id"]), "current": str(task.get("_group_member") or task["id"]),
                        "order": [i for i in ids if i != str(task["id"])] + ([str(task["id"])] if str(task["id"]) in ids else [])}
    _write_box(task["id"], rec)
def _valid_box_record(rec):
    return isinstance(rec, dict) and all(rec.get(k) for k in ("lane", "did", "t0", "t_start")) and (rec.get("setup") or all(rec.get(k) for k in ("bg", "end", "run")))
def box_record(tid):
    """The record of a box job a stopped runner left behind, or None; a grouped member answers with its group's record."""
    try: rec = json.loads(_box_file(tid).read_text())
    except (OSError, ValueError):
        try: files = (_run.ROOT / "live").glob("*.box.json")
        except Exception: return None
        for f in files:
            try: r = json.loads(f.read_text())
            except (OSError, ValueError): continue
            g = r.get("group") if isinstance(r, dict) else None
            if isinstance(g, dict) and tid in (g.get("order") or []) and _valid_box_record(r): return r
        return None
    return rec if _valid_box_record(rec) else None
def _box_records():
    return {t: r for f in (_run.ROOT / "live").glob("*.box.json") if (r := box_record(t := f.name[:-len(".box.json")]))}
def attach_boxes(only=None):
    """Boxes that may still run a recorded job: agent37._load() keeps them out of the pool."""
    return {r["did"] for r in _box_records().values() if only is None or r.get("prov", "agent37") == only}
def _drop_box(tid, did, delete=True, prov=None):
    _box_file(tid).unlink(missing_ok=True)
    back = _run.sandbox_ssh if (prov == "ssh" or (prov is None and ssh_did(did))) else agent37
    try: (back.delete if delete else back.release)(did)
    except Exception as exc: logging.getLogger(__name__).debug("box drop failed: %s", type(exc).__name__)
def _free_box(tid, did, prov=None): _drop_box(tid, did, True, prov)
def _release_group_members(rec, skip=()):
    """A group record is gone or gave up: put every member brief still in taken/ back in the queue (the primary is restart_row's)."""
    g = rec.get("group") if isinstance(rec, dict) else None
    if not isinstance(g, dict): return
    for mid in g.get("order") or []:
        if mid in skip: continue
        f = _run.TAKEN / f"{mid}.md"
        if f.exists():
            try: _run.group_release([{"file": f}])
            except Exception as exc: logging.getLogger(__name__).debug("group release failed: %s", type(exc).__name__)
def reattach_boxes():
    """After a restart: each recorded box job gets its slots back at once and a thread that waits for it like the worker that started it."""
    records = _box_records()
    keep = {r["did"] for r in records.values() if r.get("prov", "agent37") == "ssh"}   # their leases still run a job: the takeover needs them
    try: _, left = _run.sandbox_ssh.release_leftovers(pathlib.Path(_run.ROOT) / "live", keep=keep)
    except Exception as e: left = [f"{type(e).__name__}: {e}"]   # cleanup of old leases must not stop the runner's start
    left and _run.note("-", "-", "ssh box leases left behind not released", "; ".join(str(d)[:60] for d in left)[:200])   # leases a dead runner never released
    for tid, rec in records.items():
        f, lane = _run.TAKEN / f"{tid}.md", rec["lane"]
        if not f.exists():   # cancelled, finished or queued again meanwhile
            _free_box(tid, rec["did"], rec.get("prov")); _release_group_members(rec); continue
        task = {"id": tid, "file": f, "t_start": rec["t_start"]}
        try:
            headers, brief = parse_headers(f.read_text()); opts = options(headers); cwd, brief = _run.rv_retarget(tid, headers["cwd"], brief, opts); pools.LANES[lane]
            assert os.path.isdir(cwd), f"worktree gone: {cwd}"
            task.update(cwd=cwd, brief=brief, opts=opts, key=_run.repo_slot(cwd, tid.startswith("rv"), opts, tid, brief)[1])
        except Exception as e:
            _run.note(lane, tid, "reattach failed", f"{type(e).__name__}: {e}"[:120]); _free_box(tid, rec["did"], rec.get("prov")); _release_group_members(rec, skip=(tid,)); _run.restart_row(lane, task, None); continue
        opts.pop("media", None)   # made before the box run
        try:
            from swarm.core import queue as _queue
            task["git_repo"] = _queue.git_repo(cwd)
        except Exception: task["git_repo"] = ""
        if tid.startswith("rv") and rec.get("start"): opts["at"] = rec["start"]
        if rec.get("box_only"): task["box_only"] = True
        if rec.get("tier"): task["_tier"] = rec["tier"]
        if rec.get("scratch"):
            task["_scan_tree"] = True
            if rec.get("job_tmp"): task["_job_tmp"] = rec["job_tmp"]
        with pools.lock: pools.active[lane] += 1; _run.running.append(task["key"])
        if rec.get("prov", "agent37") == "agent37": A37_SLOTS.adopt(); rec["slot"] = True
        BOXED[tid] = rec["did"]
        task["box_provider"] = rec.get("prov", "agent37")
        threading.Thread(target=_reattach, args=(lane, task, rec)).start()
def _reattach(lane, task, rec):
    """Take over one recorded box job: wait for it, or collect what it left; a box that does not know it gives the brief back."""
    tid, did, state = task["id"], rec["did"], "box unreachable"
    prov = rec.get("prov", "agent37")
    def let_go():   # the job never reached sandbox_once, which frees all of this itself
        if rec.pop("slot", None): _free_box(tid, did, prov); A37_SLOTS.release()
        elif prov == "ssh": _free_box(tid, did, prov)
        BOXED.pop(tid, None)
    if rec.get("setup"): state = "setup"   # no job state exists yet: the same box is leased, but its setup must run again
    else:
        for i in range(PROBE_TRIES):
            if pools.STOPPING[0]: return
            try: state = (agent37 if prov == "agent37" else _run.sandbox_ssh).bg_state(did, rec["bg"]); break
            except Exception as e:
                if _run.cancel_requested(tid): state = "running"; break   # its watcher ends it like any cancelled job
                if i == PROBE_TRIES - 1: _run.note(lane, tid, "reattach failed", _run.scrub(str(e))[:120])
                else: time.sleep(PROBE_WAIT_S)
    if pools.STOPPING[0]: return
    if state not in ("running", "done", "dead", "setup"):
        let_go(); _release_group_members(rec, skip=(tid,)); _run._release(lane, task); _run.restart_row(lane, task, None); return
    if state == "dead": rec.update(dead=True, end=1)   # no result will come: collect its commits now, like a timeout
    _run.note(lane, tid, "reattached", did, state); task["_attach"] = rec
    end, got, log = _run._observe(lane, task); HOST.discard(tid)
    if pools.STOPPING[0]: return
    let_go(); _run._finish(lane, task, end, got, log, rec["t_start"])
def land_writes(lane, task, files, writes):
    return outputs.land_writes(lane, task, files, writes, write_ok, _run.note)
def group_public_only(lane): return bool(pools.LANES[lane][2]) if lane in pools.LANES else True
BOX_LANE_KEYS = ("tool", "model", "variant", "gateway", "time_limit_s", "cost", "privacy", "cap", "floor_usd")
HAMSTER_BOX_SECRETS = "~/secrets/hamster"
def box_routing(lane):
    """The routing file a box gets: this job's lane and nothing else. No address, key, host path, repo list or other lane leaves the host."""
    L = pools.R["lanes"].get(lane) or {}
    cfg = {"lanes": {lane: {k: L[k] for k in BOX_LANE_KEYS if k in L}}, "kinds": {}, "quota": {}, "schedule": {"total": 1},
           "repos": {"workspace": "", "public": [], "safe": [], "private": [], "shared_dirs": []}}
    if L.get("tool") == "hamster":
        cfg["site"] = {"hamster_secrets": HAMSTER_BOX_SECRETS, "hamster_instance": _config.site("hamster_instance"), "hamster_org": _config.site("hamster_org")}
    return json.dumps(cfg).encode()
def _job_keys(lane, opts):
    """Every secret a box result of this lane could carry: its env values and the lane's own keys."""
    keys = _secrets.env_secret_values((opts or {}).get("env"))
    try: return keys + _run.key_forms([lane])
    except Exception: return keys
def ssh_may(lane, task, tree, open_ok=None):
    """Your server may take this job: reachable, the repo not denied, the lane not limited there, and private work only from a lane that may read it."""
    opts = task.get("opts") or {}
    open_ = _run.sandbox_ssh.available() if open_ok is None else open_ok
    return bool(open_ and _run.sandbox_ssh.allowed(tree[1]) and not pools.box_limited(lane, "ssh") and box_private_ok(lane, task))
def provider_names(names=None):
    """The box providers to try, in order. Your own server costs nothing per job, so it goes before agent37 also when only that is named."""
    names = list(names or settings.get("sandbox.provider", pools.R))
    return names if "ssh" in names or "agent37" not in names else ["ssh", *names]
def _own_providers(available=True, private=False):
    """Configured providers besides the two built-in ones that take offloaded jobs; during a restart drain only ones a restarted runner can adopt, and for a private brief only ones that may hold private code."""
    names = [n for n in provider_names() if n not in ("ssh", "agent37")]
    found = providers.load()[0] if names else {}
    restart = bool(names and _run and getattr(_run, "draining", lambda: "")() == "restart")
    return [p for n in names if (p := found.get(n)) and p.OFFLOAD
            and (not available or p.available()) and (not restart or p.SURVIVES_RESTART) and (not private or p.PRIVATE)]
def _provider_order(job, only, restart):
    found, broken = providers.load(); order, why = [], []
    for n in dict.fromkeys(provider_names(only)):
        p = found.get(n)
        if p is None: why.append(f"{n}: " + broken.get(n, "no such provider file"))
        elif pools.box_limited(getattr(job, "lane", ""), n): why.append(f"{n}: free limit used up")
        elif restart and not p.SURVIVES_RESTART: why.append(f"{n}: restart drain")   # the next runner could not adopt the job
        elif not p.PRIVATE and a37_only(job.task, job.tree): why.append(f"{n}: may not hold private code")
        elif not p.ready(job):
            reason = (getattr(p, "why", lambda: "")() if hasattr(p, "why")
                      else (agent37.HALT[0] or "no key or low balance") if n == "agent37" else ssh_down() if n == "ssh" else "")
            why.append(f"{n}: not ready" + (f" ({reason})" if reason else ""))
        else: order.append(p)
    if not order: raise RuntimeError("no sandbox provider: " + "; ".join(why))
    return sorted(order, key=lambda p: not getattr(p, "FLAT", False))  # only ready providers, flat cost first
class BoxRun:
    """One job on its way to a box: what a provider's open(job) reads, and what it leaves for the end of the run."""
    def __init__(self, lane, task, tree, fresh, login, attach):
        self.lane, self.task, self.tree, self.fresh, self.login, self.attach = lane, task, tree, fresh, login, attach
        self.env, self.host = task["opts"].get("env"), sys.modules[__name__]
        self.on_start = self.after = None; self.left = False
def _sandbox_order(found, lane, task, tree, box, att, ssh_only, only, restart, o):
    if att: return [found[att.get("prov") or "agent37"]]
    elif ssh_only:
        if not ssh_may(lane, task, tree, open_ok=ssh_admit(task)):
            why = ("brief is private" if _run.brief_private(task.get("brief", ""), o, task.get("id", ""))
                   else "repo denied on box" if not _run.sandbox_ssh.allowed(tree[1])
                   else "ssh box limited" if pools.box_limited(lane, "ssh")
                   else ssh_admit_why())
            raise SshBusy(f"no sandbox provider: {why}")
        return [found["ssh"]]   # it must not spill to a billed box
    else: return _provider_order(box, only, restart)

def _sandbox_collect(lane, task, tree, log, o, writes, got, p, did, rc, text, patch, files):
    env_keys = _secrets.env_secret_values(o.get("env"))
    text = _secrets.scrub(_run.scrub(text), values=env_keys)
    secrets = env_keys + _run.key_forms([lane]); pb = patch if isinstance(patch, bytes) else patch.encode()
    blobs = [(pb, files or b""), *[((r.get("patch") or b""), (r.get("files") or b"")) for r in task.get("group_results", ())]]
    if any(s.encode() in a or s.encode() in b for a, b in blobs for s in secrets) or _tar_has_secret(files, secrets) or any(_tar_has_secret(r.get("files") or b"", secrets) for r in task.get("group_results", ())): raise outputs.KeyInResult("key in box result")
    kept, lost, moves = job.park_refs(tree[1], task["id"], got or {}, secrets)
    if _run.base(task["id"]).startswith("rv"): moves = {}
    adopted = bool(got and (rc != 0 or got.get("own")) and job.adopt_own(tree[1], task["id"], got))
    if got: job.drop_own(tree[1], task["id"])
    if got and got.get("warn"): _run.note(lane, task["id"], got["warn"])
    if kept: _run.note(lane, task["id"], "box branches parked", ", ".join(kept))
    if lost: _run.note(lane, task["id"], "box branches NOT brought back", "; ".join(lost)[:400])
    refs_log = "".join(f"box branches {k}: {', '.join(v)}\n" for k, v in ((f"parked at refs/swarm-box/{task['id']}/", kept), ("NOT brought back", lost)) if v)
    body = f"sandbox {p} {did} rc={rc}\n{refs_log}{text}"; log.write_text(body)
    if rc != 0 or task.get("keep"):
        log.with_suffix(".box.log").write_text(body)
        task["tail"] = next((l.strip() for l in reversed(re.sub(r"\x1b\[[0-9;]*m", "", text).splitlines()) if l.strip()), "")[:160]
    if writes and files: land_writes(lane, task, files, writes)
    if patch.strip():
        err = ""
        if not adopted:
            err = outputs.apply_patch(tree[1], pb, secrets, _run.reset_tree, lambda flags, why: _run.note(lane, task["id"], f"patch apply {flags} failed", why))
        (_run.OUT / f"{task['id']}.patch").write_bytes(pb)
        if err: raise RuntimeError("patch did not apply: " + err[:200])
    if files:
        outputs.extract_files(files, _run.OUT / f"{task['id']}.files")
    if _run.git(tree[1], "status", "--porcelain"):
        own_msg = ((got or {}).get("own") or {}).get("message") or ""
        _run.commit_all(tree[1], task, own_msg or f"sandbox result of {task['id']}")
    _run.note(lane, task["id"], "sandbox", p, did, f"rc={rc}")
    state = f"fail rc={rc}" if rc != 0 else "fail box-branches" if lost else "ok"
    kept = [entry for entry in kept if entry.startswith("lane/")]
    if state == "ok" and kept: task["box_refs"], task["box_moves"] = kept, moves
    if lost and rc == 0: task["tail"] = ("branches not brought back: " + "; ".join(lost))[:160]
    model = task.get("model_eff") or (pools.LANES.get(lane) or (None,))[0] or (pools.R["lanes"].get(lane) or {}).get("model")
    free_elsewhere = rc != 0 and box_free_limit(lane, task, tree, p, _run.free_limit_line(text or "", lane, model, rc))
    if rc != 0 and _run.model_tool_run(task, lane):
        if free_elsewhere:
            state = "requeued"; task.pop("quota_line", None)
        elif _run.quota_check(task, lane, text, rc, model): state = "quota"
    if task.get("keep") and (state != "ok" or (_run.git(tree[1], "rev-parse", "HEAD") == task.get("start") and not _run.git(tree[1], "status", "--porcelain"))):
        return state, "kept", log.name
    return state, _run.receipt(task, tree, lane, state), log.name

def _member_lands(lane, task, res, sec, p, did, delivered):
    """One grouped member ended: refuse a result holding a key before anything is written or applied, else finish it at once."""
    pb, fb = res.get("patch") or b"", res.get("files") or b""
    said = str(((res.get("refs") or {}).get("own") or {}).get("message") or "").encode()   # becomes the host commit message
    if any(s.encode() in x for s in sec for x in (pb, fb, said)) or _tar_has_secret(fb, sec): raise outputs.KeyInResult("key in box result")
    specs = task.get("group") or []
    primary = next((s for s in specs if str(s.get("id")) == task["id"]), None)
    one = next((s for s in specs if str(s.get("id")) == str(res.get("id"))), None)
    if primary is None or one is None or one is primary: return
    _run.group_finish(lane, [primary, one], [res], p, did, skip=frozenset(delivered), keys=sec)
    delivered.add(str(res.get("id")))


def sandbox_once(lane, task, tree, log, fresh, timeout=None, only=None, branches=(), login=None):
    o = task["opts"]; att = task.pop("_attach", None); found = providers.load()[0]; setup_box = bool(att and att.get("setup"))
    timeout = timeout or (int(o["timeout"]) if str(o.get("timeout", "")).isdigit() else settings.get("sandbox.run_timeout_s", pools.R))
    delivered = task.setdefault("_delivered", set())   # grouped members whose result already landed
    if not task.pop("_tier_resume", False) and (not att or setup_box): _run.reset_tree(tree[1], task.get("start") or tree[3])
    paths = o.get("paths", "")
    carried = [p for p in (_run.git(tree[1], "diff", "--name-only", "-z", f"{tree[3]}..HEAD") or "").split("\0") if p] if paths else []
    writes = task.get("box_writes") or {}; wrels = list(writes.values())
    collect = (o.get("collect", "") + (f' -C "$HOME" {" ".join(shlex.quote(r) for r in wrels)}' if wrels else ""))
    ssh_only = login or o.get("ssh_only")   # never spills onto a billed or cloud box
    restart = _run.draining() == "restart"
    box = BoxRun(lane, task, tree, fresh, login, att)
    order = _sandbox_order(found, lane, task, tree, box, att, ssh_only, only, restart, o)
    task.pop("box_refs", None); task.pop("box_moves", None); routing_cfg = box_routing(lane)
    got = {}; prepared = None
    ran, started = False, [False]   # set once the job's command is about to run: after that no second provider runs it
    p = did = prov = None; setup0 = 0.0
    sec = _job_keys(lane, o)
    def record(): _run.write_settings(lane, task, task.get("model_eff"), task.get("variant_eff", (pools.R["lanes"].get(lane) or {}).get("variant")), "agent37" if p == "ssh" else p)
    def starting(backend, did):
        def before_run():
            if o.get("box_key") and not getattr(prov, "KEY_ENV", False): _put_key(did, backend)
            box_tool = tools.of(pools.R["lanes"].get(lane, {}))
            if login and getattr(box_tool, "box_runtime", None): backend.put(did, box_tool.box_program, pathlib.Path(box_tool.box_runtime))
            started[0] = True; task["_box_started"] = True; setup = round(time.time() - setup0, 3)
            for x in task.get("group") or (): x["setup_s"] = setup; (x.get("task") or {}).update(setup_s=setup)
            task["setup_s"] = setup; record()
        return before_run
    def run_box(backend, did, run_timeout, **kw):
        """run_job for one brief, or run_group for a same-project group; a group record is kept under its primary id."""
        kw = dict(kw); kw.pop("backend", None); kw.pop("branches", None)
        class _Exec:
            def run(self, cmd, *a, **k):
                return backend.drs(did, cmd, *a, **k)
        ctx = BoxContext(lane=lane, job_id=task["id"], tree_path=tree[1], box=backend, exec=_Exec(),
                         branch=branches[0] if branches else "", env=dict(o.get("env") or {}) if prov.ENV else {}, extra_paths=tuple(carried or ()))
        if task.get("group"):
            orig_start, att_rec = kw.pop("on_start", None), kw.pop("attach", None)
            if orig_start:
                def group_start(st, mid):
                    task["_group_member"] = mid
                    return orig_start(st)
                kw["on_start"] = group_start
            kw["on_result"] = lambda res: _member_lands(lane, task, res, sec, p, did, delivered); kw["public_only"] = group_public_only(lane)
            if att_rec is not None: kw["attach"] = att_rec
            rc, text, patch, files, results = job.run_group(did, task["id"], tree[1], task["group"], run_timeout, paths, backend=backend, branches=branches,
                                                            extra_paths=carried, lane_refs=got, snapshot=prepared, **kw)
            task["group_results"] = results
            return rc, text, patch, files
        return job.run_job(did, task["id"], tree[1], o["run"], collect, run_timeout, paths, backend=backend, branches=branches,
                           extra_paths=carried, lane_refs=got, snapshot=prepared, ctx=ctx, **kw)
    def run_providers():
        nonlocal prepared, ran, p, did, prov, setup0
        full = None
        waits = 0
        rc = text = patch = files = None
        while True:
            full = None
            for i, prov in enumerate(order):
                p, backend = prov.name, prov.backend
                box.on_start = box.after = None
                if got: got.clear()
                adopting = bool(att and getattr(prov, "resume_take", None))
                if not (prov.resume_take() if adopting else prov.take()): continue
                try:
                    setup0 = time.time(); record()
                    if not att or setup_box: prepared = job.prepare(tree[1], backend, paths, carried, branches, load_stop=_run.load_limits()[0], other_running=lambda: sum(pools.active.values()) > 1)
                    with prov.open(box) as did:
                        BOXED[task["id"]] = task["box_id"] = did
                        task["box_provider"] = p
                        if prov.delete: BOX_DELETE[did] = prov.delete
                        try:
                            if att and not setup_box: kw = {"attach": att}
                            else:
                                if prov.OFFLOAD: ship_done_reports(did, task, backend=backend)
                                keyb64 = base64.b64encode(_run.api_key().encode()).decode() if (o.get("box_key") and getattr(prov, "KEY_ENV", False)) else None
                                kw = {"before_run": starting(backend, did), **({"env": o.get("env")} if prov.ENV else {}), **({"on_start": box.on_start} if box.on_start else {}), **({"key_b64": keyb64} if keyb64 else {})}
                            rc, text, patch, files = run_box(backend, did, timeout, routing_cfg=routing_cfg, transcript=log.with_suffix(".session.json"), **kw)
                        finally:
                            BOX_DELETE.pop(did, None)
                    if box.left: return ("stopped", "-", log.name), None
                    ran = True
                    break
                except Exception as e:
                    if prepared: prepared["snap"].cleanup()
                    task.pop("box_id", None)
                    if not pools.STOPPING[0]: BOXED.pop(task["id"], None)
                    if isinstance(e, _run.sandbox_ssh.BoxFull) and not started[0]:
                        full = e
                        if i < len(order) - 1:
                            _run.note(lane, task["id"], f"sandbox {p} full, trying {order[i + 1].name}", _scrub_box_error(task, e)[:120])
                            continue
                        break
                    if ssh_only and not started[0]: raise SshBusy(str(e)) from None
                    if started[0] or i == len(order) - 1: raise
                    _run.note(lane, task["id"], f"sandbox {p} failed, trying {order[i + 1].name}", _scrub_box_error(task, e)[:120])
                finally:
                    if adopting: prov.resume_give()
                    else: prov.give()
            if ran: break
            if full is not None and waits < 5 and not pools.STOPPING[0] and not _run.cancel_requested(task["id"]):
                waits += 1
                time.sleep(1)
                continue
            break
        return None, (full, rc, text, patch, files)
    early, run_result = run_providers()
    if early is not None: return early
    full, rc, text, patch, files = run_result
    if not ran:
        if full is not None: raise SshBusy("no sandbox provider: no free slot: " + _scrub_box_error(task, full)[:110])
        raise (SshBusy if ssh_only else RuntimeError)("no sandbox provider: no free slot")
    try:
        return _sandbox_collect(lane, task, tree, log, o, writes, got, p, did, rc, text, patch, files)
    finally:
        if box.after: box.after()
def _left_running(tid):
    """The runner is stopping and this job is on record: box, job and record stay for the next runner."""
    return pools.STOPPING[0] and _box_file(tid).exists()
def sandbox_run(lane, task, tree, cwd):
    o = task.get("opts", {}); where = o.get("where")
    if where not in ("sandbox", "sandbox-or-local") or not o.get("run") or not tree: return None
    if blocked := box_block_reason(lane):
        _run.note(lane, task["id"], "sandbox skipped, running local", blocked)
        task["host_reason"] = "box fallback"
        return None
    log = _run.OUT / f"{task['id']}.{lane}.log"; err = ""
    for fresh in (False, True):
        try:
            return sandbox_once(lane, task, tree, log, fresh, branches=_run.box_branches(task.get("brief", ""), tree[1] if tree else task.get("cwd"), strict=_run.base(task["id"]).startswith("rv")))
        except CommitError as e:
            msg = _run.scrub(str(e))[:300]
            _run.note(lane, task["id"], "commit failed, work left in worktree", msg)
            return "fail commit", msg, log.name
        except Exception as e:
            if _run.cancel_requested(task["id"]): return "cancelled", "-", log.name
            if pools.STOPPING[0]: return "stopped", "-", log.name
            err = _secrets.scrub(_run.scrub(str(e)), values=_secrets.env_secret_values(o.get("env")))[:300]
            if task.get("_box_started"):
                _run.note(lane, task["id"], "sandbox job already started, not retried", err)
                log.write_text(f"sandbox failed: {err}\n"); task["no_retry"] = True   # no other lane reruns it either
                return "fail sandbox", "no-run", log.name
            if "already exists in working directory" in err:
                _run.note(lane, task["id"], "sandbox FAILED (patch conflict, not retried)", err)
                task["no_retry"] = True; return "fail sandbox", "no-run", log.name
            _run.note(lane, task["id"], "sandbox error" + (" (fresh sandbox failed too)" if fresh else " (retrying on a fresh sandbox)"), err)
    if where == "sandbox-or-local": _run.note(lane, task["id"], "sandbox failed, running local (sandbox-or-local)", err); task["host_reason"] = "box fallback"; return None
    if any(k in err for k in OWN) and not task["id"].endswith("-retry"):
        hint = "own-code error: patch boxes/job.py or this brief (paths:/run:) before this retry runs"
        keep = "".join(f"{k}: {o[k]}\n" for k in ("output", "check", "review", "worktree", "branch", "campaign", "campaign_from", "session", "privacy", "media", "timeout") if o.get(k))
        extra = "".join(f"{k}: {o[k]}\n" for k in ("paths", "collect") if o.get(k))
        _run.queue_brief(_run.QUEUE / f"{fit_id('', task['id'], '-retry')}.md", f"cwd: {task['cwd']}\nlane: {lane}\n{_run.spawn_by_line(task)}{keep}where: sandbox\nrun: {o['run']}\n{extra}{task['brief']}\nPrevious attempt failed: {err}\nFix hint: {hint}\n", hold_running=False)
        _run.note(lane, task["id"], "sandbox own-code error: requeued as -retry", err)
    else:
        _run.note(lane, task["id"], "sandbox FAILED (no host run)", err)
        _run.recipient.run_notice(["python3", _run.BUS, "post", "--idempotency-key", f"sbxfail-{task['id']}", "--sender", settings.get("site.sender"), "--recipient", _run.recipient.bus_recipient(_config.site("launcher")), "--kind", "report",
                        "--summary", f"swarm sandbox job {task['id']} failed twice, not run on host: {err[:200]}", *_run.recipient.meta_evidence_args(settings.get("site.sender"))], capture_output=True, cwd=_config.site_path("bus").parents[1] if _config.site("bus") else None)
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
    return LAND_BOX_NOTE if _run.base(tid).startswith("landprep-") or kind_prefix(tid, "land") else ""
_REPORT_KIND = re.compile(r"(?i)^(?!\W*(?:fix|build|add|implement|write|change|make)\b).*\b(?:triage|scan|audit|review|survey)\b")
_ANSWER_ASK = re.compile(r"(?i)\b(?:last|final) message\b")
def full_report(brief, final, repo):
    """True when a triage brief that lists branches by pattern and wants its answer in the last message got one: "<branch>: LANDED|DROPPED|OBSOLETE|WORTH" for a third of the ones this host has. Anything else gets the retry."""
    head = next((l for l in (brief or "").splitlines() if l.strip()), "")
    if not _REPORT_KIND.match(head) or not _ANSWER_ASK.search(brief): return False
    if re.search(r"(?im)^[\W_]*(?:BLOCKED|NO HOST DATA)\b", final or ""): return False
    refs = [b for b in _run.listed_refs(brief, repo) if not re.match(r"(?:rv|res-)", b.rsplit("/", 1)[-1])]
    def judged(b):   # the last part of a name alone only when it is no plain word
        short = b.rsplit("/", 1)[-1]; name = "|".join(map(re.escape, [b, short] if "-" in short else [b]))
        return bool(re.search(rf"(?m)^[\W\d_]*(?:{name})[ \t*_`|:()\u2013\u2014-]+(?:LANDED|DROPPED|OBSOLETE|WORTH)\b(?!\s*\?)", final or ""))
    named = sum(map(judged, refs))
    return named > 0 and 3 * named >= len(refs)
def box_block_reason(lane):
    """Why this lane may not run on a box, or "": names the CLI/login or key that would have to be on the box."""
    L = pools.R["lanes"].get(lane, {}); model = pools.LANES[lane][0]
    if L.get("via_gateway"): return "lane cannot run on box: local gateway"
    if "key" in L and not _run.offload_key(lane): return "lane cannot run on box: lane key stays on host"
    if not model:
        tool = tools.of(L)
        if tool.sign_in and not tool.box_login: return f"lane cannot run on box: {tool.name or '?'} CLI stays on this host"
        if _run.sandbox_ssh.signed_in(tool.name): return ""
        return f"lane cannot run on box: {tool.name or '?'} " + ("CLI needs sign-in" if tool.sign_in else "has no box support")
    return ""
def host_path_reason(task, tree, lane=None):
    """Which pin kept a brief on this host, as one fixed label, from the same reason host_only decides by."""
    if tree and tree[1] and not _run.sandbox_ssh.allowed(tree[1]): return "repo denied on box"
    reason = host_pin(task, tree, None, lane)
    return reason["kind"] if reason else "brief names host path"
def _scratch_tree(task):
    """An empty scratch git repo for a no-git folder scan; its tree is committed back nowhere and lives under the job temp."""
    d = task.get("_job_tmp")
    if not d:
        d = task["_job_tmp"] = tempfile.mkdtemp(prefix="swarm-j-")
        task["_scan_made_tmp"] = True
    elif not os.path.isdir(d): task["_scan_made_tmp"] = True
    root = pathlib.Path(d) / "scan-repo"
    if not (root / ".git").exists():
        root.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "GIT_AUTHOR_NAME": "s", "GIT_AUTHOR_EMAIL": "s@s", "GIT_COMMITTER_NAME": "s", "GIT_COMMITTER_EMAIL": "s@s", "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(root), "commit", "--allow-empty", "-qm", "scratch"], check=True, capture_output=True, env=env)
    task["_scan_tree"] = True
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return (str(root), str(root), "main", head)
def _bring_scratch_back(task, tree, head):
    """Return self-contained scratch results to the job directory before cleanup."""
    cwd, scratch = task.get("cwd") or "", tree[1] if tree else ""
    if not cwd or not scratch: return
    names = subprocess.run(["git", "-C", scratch, "diff", "--name-only", "-z", f"{head}..HEAD"], capture_output=True, check=True).stdout
    for raw in names.split(b"\0"):
        name = os.fsdecode(raw)
        rel = pathlib.Path(name)
        if not name or rel.is_absolute() or ".." in rel.parts: continue
        dst = pathlib.Path(cwd) / rel
        if dst.exists() or not dst.resolve().is_relative_to(pathlib.Path(cwd).resolve()): continue
        data = subprocess.run(["git", "-C", scratch, "show", f"HEAD:{name}"], capture_output=True, check=True).stdout
        dst.parent.mkdir(parents=True, exist_ok=True)
        with dst.open("xb") as f: f.write(data)
def _drop_scratch(task):
    """Remove this task's scratch scan repo when its offload call ends, and forget box-only flags a host fallback must not keep."""
    if not task.pop("_scan_tree", False): return
    d = task.get("_job_tmp")
    if d:
        shutil.rmtree(pathlib.Path(d) / "scan-repo", ignore_errors=True)
        if task.pop("_scan_made_tmp", False):
            task.pop("_job_tmp", None); shutil.rmtree(d, ignore_errors=True)
    task.pop("ssh_only", None)
_NOT_EARLY = object()

def _offload_host_reason(task, reason):
    boxless = str(reason or "").startswith("lane cannot run on box")
    pinned = task.get("opts", {}).get("where") == "host"
    if pinned and not boxless:
        if str(task.get("id") or "").startswith("landhost-"):
            reason = "lane cannot run on box: land job merges the host checkout"
        else:
            reason = "pinned where:host"
        boxless = True
    task["host_reason"] = ("box fallback" if (BOX_FAILS.get(task["id"]) or task.get("host_reason") == "box fallback") and not boxless else reason)

def _full_box_note(lane, task, detail):
    """Record a full-server hold once per sandbox.box_wait_s window, with the load numbers, and tell the runner how long to back off."""
    tid, now = task["id"], time.time()
    wait_s = settings.get("sandbox.box_wait_s", pools.R)
    rec = BOX_FULL.get(tid)
    fresh = rec is None or now >= rec[1]
    if fresh: rec = BOX_FULL[tid] = (now, now + wait_s)
    task["_box_hold_until"] = rec[1]
    if not fresh: return
    why = ssh_admit_why()
    if "full by load" in why and why not in detail: detail = f"{detail}; {why}" if detail else why
    _run.note(lane, tid, "box full", detail)

def _offload_admit(lane, task, tree):
    att = task.pop("_attach", None); why = "reattached after a restart"
    scan_tree = False
    if att and tree is None:
        if not att.get("scratch"): return _offload_host_reason(task, "other: no git tree"), tree, scan_tree, att, why
        tree = _scratch_tree(task); scan_tree = True
    if not att:
        if blocked := box_block_reason(lane): return _offload_host_reason(task, blocked), tree, scan_tree, att, why
        if not (tree and _run.git(tree[1], "rev-parse", "HEAD")):
            if not tree and not host_file_brief(task, None, None, lane) and not _run.sandbox_ssh.denied(task.get("cwd") or ""):
                tree = _scratch_tree(task); scan_tree = True
            else:
                r = host_pin(task, None, None, lane) if not tree else None
                kind = (r or {}).get("kind") if r else None
                return _offload_host_reason(task, kind if kind and kind != "no git tree" else "other: no git tree"), tree, scan_tree, att, why
        if heavy_host_hold(lane, task, tree):
            down = ssh_down()   # another provider answers but is full: still say the server does not
            _run.note(lane, task["id"], "held", "heavy brief waits for a box; a host run hits the job cap and reads as oom" + (f"; {down}" if down else "")); return ("held", "-", "-"), tree, scan_tree, att, why
        own = _own_providers(private=a37_only(task, tree))
        if time.time() < pools.paused.get("agent37", 0) and not ((_run.sandbox_ssh.available() and _run.sandbox_ssh.slot_free() and not pools.box_limited(lane, "ssh")) or any(p.slot_free() for p in own)): return _offload_host_reason(task, "other: box pool held"), tree, scan_tree, att, why
        if not box_available():
            if down := ssh_down(): _run.note(lane, task["id"], "warning box skipped", down)
            return _offload_host_reason(task, "other: boxes unavailable"), tree, scan_tree, att, why
        if BOX_FAILS.get(task["id"], 0) >= 2: return _offload_host_reason(task, "box fallback"), tree, scan_tree, att, why
        if task.get("opts", {}).get("where") == "host": return _offload_host_reason(task, "pinned where:host"), tree, scan_tree, att, why
        why = "box only" if task.get("box_only") else offload_why(lane, task, tree)
        if not why: return _offload_host_reason(task, host_path_reason(task, tree, lane) if host_file_brief(task, tree, None, lane) else "offload not triggered"), tree, scan_tree, att, why
        if not box_slot_free(lane):
            _full_box_note(lane, task, "waits for a slot")
            return ("held", "-", "-"), tree, scan_tree, att, why
    return _NOT_EARLY, tree, scan_tree, att, why

def _offload_model(L, task, att, login, ta):
    if login: model, variant = L["model"], None
    elif ta: model, variant = ta["model"], task.get("opts", {}).get("variant") or L.get("variant")
    else: model, variant = pools.pool_model(L, task.get("opts", {}))
    if att: model, variant = att["model"] or model, att["variant"]
    return model, variant

def _offload_inputs(lane, task, brief, tree, scan_tree):
    reports = list(dict.fromkeys(f for t in (without_retry_note(task.get("brief") or ""), brief) for f in done_reports_named(t, read_only_job(task["id"]), cwd=task.get("cwd"))))
    if ship_over(reports):   # never a box run without some of its inputs; the fallback pin stops a re-claim for a box
        BOX_FAILS[task["id"]] = 2; _run.note(lane, task["id"], "offload kept the job on the host", "named files too big for a box")
        return _offload_host_reason(task, "other: named files too big for a box"), reports, None, None
    writes = write_targets(task, tree); shown = box_brief(brief, reports, tree and tree[1], writes, cwd=task.get("cwd")) + box_land_note(task["id"])
    if scan_tree and "ssh_only" not in task:
        task["ssh_only"] = True
    return _NOT_EARLY, reports, writes, shown

def _box_command(lane, task, tree, L, tool, login, model, variant, keyed, job_env):
    def command(member, prompt, seconds, stall_s):
        if login:
            tid, opts, body = str(member["id"]), member.get("opts") or {}, member.get("brief") or prompt
            mtree = member.get("tree") or tree
            cwd = (mtree[1] if mtree else member.get("cwd")) or ""
            base = _run.base(tid)
            build = _run.telemetry.brief_type(base, body) == "build" and bool(opts.get("edit") or not (base.startswith(("plan-", "ask-")) or body.rstrip().endswith("?")))
            j = tools.Job(tool, L, prompt, id=tid, cwd=cwd, brief=body, opts=opts, review=base.startswith("rv"), build=build, limit=seconds, on_box=True,
                          diff=lambda: _run.subq_diff(cwd, body, _run.diff_limit(tool)), diff_over=lambda: _run.subq_diff_over(cwd, body, _run.diff_limit(tool)),
                          no_diff=lambda: _run.rv_no_diff(cwd, body), public=lambda: _run.public_brief(cwd, body, opts, tid),
                          review_rules=_run.REVIEW, swarm=str(_run.tool("swarm")))
            argv = tool.command(j)
            return j.model, "".join(f"{k}={shlex.quote(v)} " for k, v in j.env.items()) + shlex.join(argv)
        return model, _run.sandbox_a37.opencode_cmd(model, prompt, stall=stall_s, variant=variant, config=job_env["OPENCODE_CONFIG_CONTENT"], **({"keyed": True} if keyed else {}))
    return command

def _offload_claim_groups(lane, task, tree, att, writes, scan_tree, L, limit, reports, contract, command, variant, run, model):
    all_reports = list(reports)
    same_base = []
    group_specs = []
    if att and isinstance(att.get("group"), dict):
        claimed = []
        for mid in att["group"].get("order") or []:
            if mid == task["id"]: continue
            mf = _run.TAKEN / f"{mid}.md"
            if not mf.exists(): continue   # already finished and closed before the restart
            try:
                mheaders, mbrief = parse_headers(mf.read_text()); mopts = options(mheaders)
                mcwd, mbrief = _run.rv_retarget(mid, mheaders["cwd"], mbrief, mopts)
                gt = {"id": mid, "file": mf, "cwd": mcwd, "brief": mbrief, "opts": mopts}
                mcwd, mtree = _run.worktree(gt)
                if not mtree: raise RuntimeError("no git worktree")
                gt.update(cwd=mcwd, tree=mtree, start=_run.git(mtree[1], "rev-parse", "HEAD"), t_start=time.time())
                try:
                    from swarm.core import queue as _queue
                    gt["git_repo"] = _queue.git_repo(mcwd)
                except Exception: gt["git_repo"] = ""
                claimed.append(gt)
            except Exception as e:
                _run.note(lane, mid, "box group member reattach failed", _scrub_box_error(task, e)[:120]); _run.group_release([{"file": mf}])
    elif not att and not writes and not scan_tree and hasattr(_run, "group_claim"):
        pre = task.pop("pre_group", None) or []
        if pre:
            try: claimed = _run.group_open(lane, pre)
            except Exception:
                _run.group_release(pre); claimed = []
        else:
            claimed = _run.group_open(lane, _run.group_claim(lane, task))
    else:
        pre = task.pop("pre_group", None) or []
        if pre: _run.group_release(pre)
        claimed = []
    if claimed:
        same_base, dropped = [], []
        for gt in claimed:
            (same_base if gt.get("tree") and gt["tree"][3] == tree[3] else dropped).append(gt)
        if dropped: _run.group_release(dropped)
        for gt in same_base:
            try:
                gopts = gt.get("opts") or {}
                glimit = int(gopts["timeout"]) if str(gopts.get("timeout", "")).isdigit() else L.get("time_limit_s", limit)
                framed, frame_name, prompt_version = _run.frames.wrap_version(gt["id"], gt["brief"], _run.telemetry.brief_type(gt["id"], gt["brief"]), lane, L, gopts, cwd=gt.get("cwd"))
                gt["frame_name"] = frame_name; gt["prompt_version"] = prompt_version; gt.setdefault("routing_version", _config.version() or None)
                gbrief = _run.job_prompt(framed, gt["cwd"], gt["tree"], glimit, pools.LANES[lane][2], gt["brief"], output=gopts.get("output") or "")
                gbrief = "\n".join(l for l in gbrief.splitlines() if "swarm search QUERY" not in l)
                greports = done_reports_named(gbrief, read_only_job(gt["id"]), cwd=gt.get("cwd"))
                if ship_over(list(dict.fromkeys([*reports, *greports]))): raise RuntimeError("named files too big for a box")
                if any(not box_ships_report(pathlib.Path(hp)) for hp in greports): contract["ssh_only"] = True
                gshown = box_brief(gbrief, greports, gt["tree"][1], cwd=gt.get("cwd")) + box_land_note(gt["id"])
                gstall = _run.sandbox_a37.REVIEW_STALL_S if read_only_job(gt["id"]) else _run.sandbox_a37.STALL_S
                gmodel, grun = command(gt, gshown, glimit, gstall)
                group_specs.append({"id": gt["id"], "cmd": grun, "branch": gt["tree"][2], "collect": gopts.get("collect", ""), "timeout": glimit,
                                    "task": gt, "model": gmodel, "variant": variant})
                all_reports = list(dict.fromkeys([*all_reports, *greports]))
            except Exception as e:
                _run.note(lane, gt["id"], "box group member not started", _scrub_box_error(gt, e)[:120]); _run.group_release([gt])
        if group_specs or (att and isinstance(att.get("group"), dict)):
            primary_spec = {"id": task["id"], "cmd": run, "branch": tree[2], "collect": task.get("opts", {}).get("collect", ""), "timeout": limit,
                            "task": task, "model": model, "variant": variant}
            group_specs.insert(0, primary_spec)
            for x in group_specs: (x.get("task") or {}).update(group_id=task["id"])
            if group_specs[1:]: _run.note(lane, task["id"], "box group", ", ".join(x["id"] for x in group_specs[1:]))
    return claimed, same_base, group_specs, all_reports

def _offload_box_result(lane, task, tree, brief, log, box_text, t2, r, head, t_box, att, limit, reports, writes, scan_tree, why, no_fb,
                        failed, quota_return, tier_fallback, release_group, box_quota_line):
    if _run.cancel_requested(task["id"]):
        release_group(); return "cancelled", "-", log.name
    if r[0] == "stopped": return r
    _run.note(lane, task["id"], "offloaded to " + (re.match(r"sandbox (\S+) ", box_text) or [None, "agent37"])[1], why)
    spent = r[0] == "fail rc=124" and (bool(att and att.get("dead")) or time.time() - t_box >= limit)   # the whole time limit is gone
    if (r[0] in ("ok", "quota") or spent) and t2.get("box_id"): task["box_id"] = t2["box_id"]
    if r[0] != "ok":
        if r[0] == "requeued": return quota_return(None, "requeued", r[2])
        _rc_run = int((re.match(r"fail rc=(\d+)$", r[0] or "") or [0, 0])[1])
        if r[0] == "quota" or (qline := box_quota_line(_rc_run)):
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
    blocked, line = ("", "") if _run.base(task["id"]).startswith(("rv", "split-")) or t2.get("box_refs") else _run.blocked_report(box_text, tree, head, box=True)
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
    answered = not changed and (bool(verdict) or _run.rulings_done(task, log.name) or _run.routing.no_change_answer(box_text, _run.base_all(task["id"]), task.get("brief", "")) or _run.routing.verdict_answer(task.get("brief", ""), final) or _run.routing.output_answer(task.get("brief", ""), final) or _run.report_noop(log.name, rf"(?i)\b({_run.NO_CHANGE})\b") and not _run.report_noop(log.name, rf"(?i)\b({_run.NOT_FOUND}|BLOCKED|NO HOST DATA)\b"))
    answered = answered or (not changed and full_report(task.get("brief", ""), final, tree[1]))
    if answered: task["reported_nochange"] = True; task.update({"review_verdict": verdict} if verdict else {})
    if scan_tree and (task["id"].startswith("ask-") or not (reports or writes)):
        _bring_scratch_back(task, tree, head)
    if not changed and _run.noop_task(task) and not _run.base(task["id"]).startswith(tuple(settings.get("site.noop_ok_prefixes"))) and not answered:
        return failed("offload gave no work, fresh box retry", "offload gave no work, needs host", r[0], n=2)
    return (r[0], _run.receipt(task, tree, lane, r[0]), r[2]) if r[1] == "kept" else r

def _offload_commit_error(lane, task, log, t2, box_text, group_done, delivered, release_group, e):
    msg = _scrub_box_error(task, e)[:160]
    _run.note(lane, task["id"], "commit failed, work left in worktree", msg)
    if t2.get("group") and t2.get("group_results") and not group_done:
        try:
            provider = (re.match(r"sandbox (\S+)", box_text) or [None, "agent37"])[1]
            closed = _run.group_finish(lane, t2["group"], t2["group_results"], provider, t2.get("box_id", "-"), skip=frozenset(delivered), keys=_job_keys(lane, t2["opts"]))
            if closed: _run.note(lane, task["id"], "box group finished", ", ".join(closed))
        except Exception as exc: logging.getLogger(__name__).debug("box group finish failed: %s", type(exc).__name__)
    release_group()
    return "fail commit", msg, log.name

def _offload_ssh_busy(lane, task, log, e, release_group):
    if _run.cancel_requested(task["id"]):
        release_group(); return "cancelled", "-", log.name
    if pools.STOPPING[0]: return "stopped", "-", log.name
    release_group()
    if _run.draining() == "restart": _run.note(lane, task["id"], "restart drain", _scrub_box_error(task, e)[:110]); return "held", "-", log.name
    task.pop("host_reason", None); _full_box_note(lane, task, "waits for a slot: " + _scrub_box_error(task, e)[:110])
    return "held", "-", log.name

def _offload_error(lane, task, tree, log, t2, box_text, e, release_group, failed, box_quota_line, tier_fallback, quota_return, no_fb):
    if _run.cancel_requested(task["id"]):
        release_group(); return "cancelled", "-", log.name
    if pools.STOPPING[0]: return "stopped", "-", log.name
    release_group()
    msg = _scrub_box_error(task, e)[:100]
    _head = (box_text or "").splitlines()[:1]
    _mrc = re.match(r"sandbox \S+ \S+ rc=(\d+)", _head[0]) if _head else None
    if qline := box_quota_line(int(_mrc[1]) if _mrc else 0):
        if (fb := tier_fallback()) is not no_fb: return fb
        return quota_return(qline)
    if "instance_limit_reached" in str(e) or re.search(r"HTTP 409\b", str(e)):
        pools.paused["agent37"] = max(pools.paused.get("agent37", 0), time.time() + 300); _run.note("-", "-", "agent37 box pool held 5 min", "HTTP 409 instance_limit_reached"); return "held", "-", log.name
    if "did not reach the box" in msg or "done report unreadable" in msg:
        _run.note(lane, task["id"], "offload kept the reports on the host", msg); return None
    retry = bool((t2 or task).get("_box_started")) and not task.get("no_retry") and not isinstance(e, outputs.KeyInResult)
    return failed("offload failed, fresh box retry" if retry else None, "offload failed, needs host", msg)

def offload(lane, task, tree, brief, limit, fresh=False):
    try: return _offload_job(lane, task, tree, brief, limit, fresh)
    finally:
        pre = task.pop("pre_group", None) or []
        if pre:
            try: _run.group_release(pre)
            except Exception as exc: logging.getLogger(__name__).debug("pre group release failed: %s", type(exc).__name__)
        _drop_scratch(task)
def _offload_job(lane, task, tree, brief, limit, fresh=False):
    L = pools.R["lanes"].get(lane, {}); _run.zdr_guard(L)
    early, tree, scan_tree, att, why = _offload_admit(lane, task, tree)
    if early is not _NOT_EARLY: return early
    keyed = "key" in L
    brief = "\n".join(l for l in brief.splitlines() if "swarm search QUERY" not in l)
    task["host_reason"] = "box fallback"
    tool = tools.of(L); login = tool.name if tool.box_login else None
    tier_plans = [] if login else pools.tier_plan(L, task); tier_i = int(task.get("_tier", 0) or 0); keep_tier = bool(task.pop("_tier_resume", False))
    ta = tier_plans[tier_i] if tier_i < len(tier_plans) else None
    model, variant = _offload_model(L, task, att, login, ta)
    task["model_eff"] = model
    log = _run.OUT / f"{task['id']}.{lane}.log"; box_text = ""
    def box_quota_line(rc=0):
        lines = [ln for ln in _run.provider_error_lines(box_text, lane, model) if _run.QUOTA.search(ln) or _run.CONCURRENCY.search(ln)]
        if rc == 124:
            pid0, _, mid0 = str(model or "").partition("/"); pid0, mid0 = pid0.lower(), mid0.lower()
            lines = [ln for ln in lines if _run.OC_STREAM_ERR.search(ln) and _run._model_match(_run.OC_MODEL.search(ln), pid0, mid0)]
        return lines[0] if lines else _run.free_limit_line(box_text, lane, model, rc)
    def hold_lane_for_quota(qline):
        task["quota_line"] = qline; _run.quota_hold(lane, task, qline, "box quota", box=True)
    no_fb = object(); no_fresh = object()
    def retry_fresh(why):
        if fresh or task.get("no_retry"): return no_fresh
        release_group()
        BOX_FAILS[task["id"]] = BOX_FAILS.get(task["id"], 0) + 1
        _run.note(lane, task["id"], why)
        return offload(lane, task, None if scan_tree else tree, brief, limit, fresh=True)
    def failed(why, msg, *detail, keep=True, n=None):
        if why and (r2 := retry_fresh(why)) is not no_fresh: return r2
        BOX_FAILS[task["id"]] = n if n is not None else BOX_FAILS.get(task["id"], 0) + 1
        _run.note(lane, task["id"], msg, *detail)
        if keep: keep_box_log(log)
        return None
    def quota_return(qline=None, state="quota", logname=None):
        if qline: hold_lane_for_quota(qline)
        try: _run.save_wip(lane, task, tree, "quota, continue")
        except CommitError as e: return "fail commit", _run.scrub(str(e))[:160], logname or log.name
        return state, _run.receipt(task, tree, lane, state), logname or log.name
    def tier_fallback():
        if nt := _run.tier_next(tier_plans, tier_i, _run.tool_errors(box_text, lane, model)):
            for k in ("quota_line", "hold", "lane_hold"): task.pop(k, None)
            task["_tier"] = nt; task["_tier_resume"] = True; _run.note(lane, task["id"], "tier 429, falling back", tier_plans[nt]["model"])
            return offload(lane, task, None if scan_tree else tree, brief, limit)
        return no_fb
    group_specs = []
    delivered = set()   # member ids whose result landed through on_result: never finished twice, never released
    def release_group():
        if group_specs: _run.group_release([x["task"] for x in group_specs[1:] if x.get("task") is not task and str(x["task"].get("id")) not in delivered])
    early, reports, writes, shown = _offload_inputs(lane, task, brief, tree, scan_tree)
    if early is not _NOT_EARLY: return early
    t2 = None
    group_done = False
    try:
        stall = _run.sandbox_a37.REVIEW_STALL_S if read_only_job(task["id"]) else _run.sandbox_a37.STALL_S
        job_env = {} if login else pools.pool_env_attempt(L, ta, tid=task.get("id"))
        if not login and tree and len(tree) > 1 and tree[1] and pools.pair_drop_all(tree[1]):   # box-safe: drop the relative CLAUDE.md entry outright, no host paths a box cannot see
            try:
                cfg = json.loads(job_env["OPENCODE_CONFIG_CONTENT"]); ins = cfg.get("instructions")
                if isinstance(ins, list) and "CLAUDE.md" in ins:
                    cfg["instructions"] = [x for x in ins if x != "CLAUDE.md"]
                    job_env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
            except (ValueError, TypeError): pass
        command = _box_command(lane, task, tree, L, tool, login, model, variant, keyed, job_env)
        try: model, run = command(task, shown, limit, stall)
        except tools.Done: return _offload_host_reason(task, "other: tool ends without a run")
        task["model_eff"] = model
        run = mirror.prelude(_run.sandbox_ssh, tree[1] and _run.git(task["cwd"], "rev-parse", "--show-toplevel"), pathlib.Path.home()) + run
        contract = {k: task["opts"][k] for k in ("output", "check", "review", "worktree", "branch", "privacy", "priority") if task.get("opts", {}).get(k)}
        copied = any(not box_ships_report(pathlib.Path(hp)) for hp in reports)
        if login or why == "ssh slot free" or task.get("ssh_only") or same_path_brief(task, tree, None, lane) or copied or scan_tree: contract["ssh_only"] = True
        claimed, same_base, group_specs, all_reports = _offload_claim_groups(lane, task, tree, att, writes, scan_tree, L, limit, reports, contract, command, variant, run, model)
        if not login: contract.update({"env": job_env} if keyed else {"box_key": True})
        t2 = dict(task, opts={"where": "sandbox", "run": run, **contract}, keep=True)
        t2["model_eff"], t2["variant_eff"] = model, variant; t2["box_files"] = all_reports; t2["box_writes"] = writes; t2["group_id"] = task["id"] if group_specs else ""
        if group_specs: t2["group"] = group_specs
        if keep_tier: t2["_tier_resume"] = True
        t2["_delivered"] = delivered
        if att: t2["_attach"] = att
        head = _run.git(tree[1], "rev-parse", "HEAD"); t_box = att["t0"] if att else time.time()
        try:
            found = providers.load()[0]; member_branches = [gt["tree"][2] for gt in (same_base if claimed else ()) if gt.get("tree") and gt["tree"][2] and gt["tree"][2] != tree[2]]
            r = sandbox_once(lane, t2, tree, log, fresh, timeout=limit, only=[n for n in provider_names() if n not in found or found[n].OFFLOAD], **({"login": login} if login else {}), branches=list(dict.fromkeys([*_run.box_branches(brief, tree[1], strict=_run.base(task["id"]).startswith("rv")), *member_branches])))
        finally:
            box_text = _run.log_text(log)
            if not pools.STOPPING[0]: BOXED.pop(task["id"], None)
        if t2.get("group") and t2.get("group_results"):
            provider = (re.match(r"sandbox (\S+)", box_text) or [None, "agent37"])[1]
            closed = _run.group_finish(lane, t2["group"], t2["group_results"], provider, t2.get("box_id", "-"), skip=frozenset(delivered), keys=_job_keys(lane, t2["opts"]))
            if closed: _run.note(lane, task["id"], "box group finished", ", ".join(closed))
            group_done = True
        return _offload_box_result(lane, task, tree, brief, log, box_text, t2, r, head, t_box, att, limit, reports, writes, scan_tree, why, no_fb,
                                   failed, quota_return, tier_fallback, release_group, box_quota_line)
    except CommitError as e:
        return _offload_commit_error(lane, task, log, t2, box_text, group_done, delivered, release_group, e)
    except SshBusy as e:
        return _offload_ssh_busy(lane, task, log, e, release_group)
    except Exception as e:
        return _offload_error(lane, task, tree, log, t2, box_text, e, release_group, failed, box_quota_line, tier_fallback, quota_return, no_fb)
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
    """Alerts, once a day each: the spending pace is over agent37.spend_month_usd, or few jobs used a box."""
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
    sent = care_checks(root)
    if bal <= agent37.cfg("balance_alert"):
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
    return bool(history.disk_hold(_run.ROOT, pools.R.get("tidy")))

def host_fault(state, log):
    if not state: return False
    if state.startswith("held"): return True
    if not state.startswith("fail"): return False
    try: tail = (_run.OUT / log).read_text(errors="replace")[-4000:]
    except OSError: tail = ""
    return bool(HOST_FAULT.search(f"{state} {tail}")) and disk_low()

def _meminfo(field):
    try: return int(re.search(field + r":\s+(\d+)", open("/proc/meminfo").read()).group(1))
    except (OSError, AttributeError, ValueError): return None

def mem_avail(): return _meminfo("MemAvailable")

def mem_floor_kb():
    """Free memory below which nothing new starts: limits.min_free_mem_kb, else a tenth of the memory, at most 4 GB."""
    return int(settings.get("limits.min_free_mem_kb") or min((_meminfo("MemTotal") or 0) // 10, 4_000_000))

def mem_ok():
    """Enough memory is free to start work. A host that cannot say how much is free (no /proc/meminfo) is not held for it."""
    avail = _run.mem_avail()
    return avail is None or avail >= mem_floor_kb()

def mem_cap_kb(mem):
    m = re.fullmatch(r"(\d+)([kKmMgG]?)", str(mem or "").strip())
    if not m: return None
    return int(m[1]) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m[2].lower()] // 1024

def host_mem_ok(mem, more=0):
    cap, avail = mem_cap_kb(mem), mem_avail()
    if cap is None or avail is None: return True
    return avail >= cap * max(1, len(HOST) + more) + _run.MEM_RESERVE_KB

def host_hold(lane):
    L = pools.R["lanes"].get(lane) or {}; tool = tools.of(L)
    if not host_busy() or (settings.lane(L, "reserve") and _run.stuck_s() > 30 and mem_ok()): return False
    if tool.box_overflow and not box_block_reason(lane) and box_slot_free():
        return True   # box-capable work of an overflow lane waits for a free box; a lane that can only run here keeps its host floor
    return not devin_floor(lane)

def host_floor():
    """A load hold never stops work that can only run here: it keeps tick.host_floor slots, unless memory is low. Other programs can hold the load up for hours."""
    return len(HOST) < settings.get("tick.host_floor", pools.R) and mem_ok()

def devin_floor(lane, own=0):
    """A lane whose tool leaves box work to others (Tool.box_overflow) keeps a few starts under a load hold."""
    tool = tools.of(pools.R["lanes"].get(lane) or {})
    if not tool.box_overflow: return False
    running = sum(n for k, n in pools.active.items() if tools.of(pools.R["lanes"].get(k) or {}) is tool)
    return running - own < settings.get("tick.devin_floor", pools.R) and mem_ok()

def load_limits():
    cores, high, low = os.cpu_count() or 1, float(_sched("load_stop")), float(_sched("load_resume"))
    if high < 0: high = float(cores)
    if low < 0: low = cores * 0.75
    if low >= high and low < 1e8: low = max(0.0, high - 2.0)
    return high, low

def host_jobs_max():
    n = int(_sched("host_jobs")); return n if n >= 0 else max(1, (os.cpu_count() or 1) // 2)

def host_full():
    return len(HOST) >= host_jobs_max()
