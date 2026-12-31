"""Agent37 sandbox provider: control plane creates one VM per job, the instance plane runs shell commands."""
from __future__ import annotations

import base64, collections, fcntl, hashlib, io, json, logging, os, pathlib, re, shlex, subprocess, threading, time
from swarm.core import config as _config, paths as _paths, settings, history
from swarm.adapters.opencode import run_args as opencode_args
from .base import box_reply, http, reply_size, size_reply
from .pins import SCAN_ID, kind_prefix

log = logging.getLogger(__name__)

CONTROL, PLANE = "https://api.agent37.com", "https://sandbox.agent37.app"
CHUNK = 90_000   # base64 chars per exec call: the whole bash -c argument must stay under the 128 KB single-argument limit
_KEY = None
HERE = _paths.ROOT
MAX_IN = None
PART, PORT, DIRECT = 90_000_000, 8801, 65_000
SENDER = '''import http.server, sys, time, os
path, port = sys.argv[1], int(sys.argv[2])
class H(http.server.BaseHTTPRequestHandler):
    timeout = 300
    def log_message(s, *a): pass
    def do_GET(s):
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = s.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a or 0); end = int(b) if b else size - 1
        end = min(end, size - 1)
        if start >= size or start > end:
            s.send_response(416); s.send_header("Content-Length", "0"); s.end_headers(); return
        s.send_response(206 if rng else 200)
        s.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        s.send_header("Content-Length", str(end - start + 1)); s.end_headers()
        left = end - start + 1
        with open(path, "rb") as f:
            f.seek(start)
            while left:
                c = f.read(min(left, 1 << 20))
                if not c: return
                s.wfile.write(c); left -= len(c)
srv = http.server.HTTPServer(("0.0.0.0", port), H); srv.timeout = 30
end = time.time() + 3600
while time.time() < end: srv.handle_request()
'''
RECEIVER = '''import http.server, sys, time
path, want, got = sys.argv[1], int(sys.argv[2]), set()
open(path, "wb").close()
class H(http.server.BaseHTTPRequestHandler):
    timeout = 300
    def log_message(s, *a): pass
    def do_PUT(s):
        off, left = int(s.path.strip("/")), int(s.headers["Content-Length"])
        with open(path, "r+b") as f:
            f.seek(off)
            while left:
                c = s.rfile.read(min(left, 1 << 20))
                if not c: return
                f.write(c); left -= len(c)
            got.add((off, f.tell()))
        s.send_response(200); s.send_header("Content-Length", "0"); s.end_headers()
srv = http.server.HTTPServer(("0.0.0.0", int(sys.argv[3])), H); srv.timeout = 30
end = time.time() + 3600
while sum(e - o for o, e in got) < want and time.time() < end:
    srv.handle_request()
'''

def cfg(k):
    return settings.get(f"agent37.{k}")


GAP = 1.0
SWEEP_BASE_S, SWEEP_MAX_S = 1800, 6 * 3600
_sweep_sched, _quiet_delete = {"misses": 0, "next": 0.0, "failed": []}, threading.local()
_notice = None   # the composition root sets it: the guarded subprocess.run for notices


def alert(text):
    """One line to you through site.notify_cmd, and to the log; never raises. True only when the command took it or none is set."""
    line = " ".join(str(text).split())[:600]
    print(f"alert: {line}", flush=True)
    cmd = [os.path.expanduser(a).replace("{subject}", "swarm boxes").replace("{text}", line) for a in settings.get("site.notify_cmd")]
    if not cmd: return True
    try:
        if _notice is None: raise RuntimeError("agent37 notice transport not configured")
        return _notice(cmd, capture_output=True, text=True, timeout=30).returncode == 0
    except Exception: return False


HALT = [""]
REFUSED = {"why": "", "until": 0.0, "wait": 0.0}
_stop_lock, _resume_lock = threading.Lock(), threading.Lock()
LIVE, _bal, _last = set(), {"at": 0, "usd": None}, {}
ACTIVE = {}
SECRET = set()
_glocks = collections.defaultdict(threading.Lock)


def key():
    global _KEY
    if _KEY is None:
        try:
            _KEY = _config.site_path("agent37_key").read_text().strip() or None
        except OSError:
            return None
    return _KEY


def balance():
    """Wallet balance in USD, re-read at most hourly (GET /v1/billing); None if unreadable."""
    if time.time() - _bal["at"] > 3600 or _bal["usd"] is None:
        try:
            _, d = _call("GET", f"{CONTROL}/v1/billing", {"Authorization": f"Bearer {key()}"})
            _bal.update(at=time.time(), usd=float(d["balance_usd"]))
        except Exception:
            _bal["at"] = time.time()
    return _bal["usd"]


def refused(why):
    """The provider answered 429 or 403: stop every call and look again after a wait that doubles while it ."""
    with _stop_lock:
        now = time.time()
        if HALT[0] and (HALT[0] != REFUSED["why"] or now < REFUSED["until"]): return
        again = REFUSED["until"] and now - REFUSED["until"] < cfg("retry_max_s")
        wait = min(2 * REFUSED["wait"], cfg("retry_max_s")) if again else cfg("retry_s")
        REFUSED.update(why=why, until=now + wait, wait=wait); HALT[0] = why
    print(f"agent37 stopped: {why}; next look in {wait / 60:.0f} min", flush=True)


def _resumed():
    """After the wait, one billing read decides: an answer lifts the stop, a refusal doubles the wait; a low balance is not lifted here."""
    with _stop_lock: stop = (REFUSED["why"], REFUSED["until"])
    if HALT[0] != stop[0] or time.time() < stop[1] or not _resume_lock.acquire(blocking=False): return False
    try:
        try: _call("GET", f"{CONTROL}/v1/billing", {"Authorization": f"Bearer {key()}"}, timeout=15); answered = True
        except Exception: answered = False
        with _stop_lock:
            if (HALT[0], REFUSED["until"]) == stop:
                if answered: HALT[0] = ""; print("agent37 answers again: boxes resume", flush=True)
                else: REFUSED["until"] = time.time() + cfg("retry_s")
    finally: _resume_lock.release()
    return not HALT[0]


def available():
    """Key present, not halted, balance above the floor. At the floor: halt and delete every live instance."""
    if not key() or HALT[0] and not _resumed(): return False
    b = balance()
    if HALT[0]: return False
    if b is not None and b <= (floor := cfg("min_balance")):
        with _stop_lock: HALT[0] = f"balance ${b:.2f} <= ${floor}"
        cleanup(); return False
    return True


def cleanup():
    for did in list(LIVE):
        try: delete(did)
        except Exception as exc:
            log.debug("agent37 cleanup delete failed did=%s: %s", did, type(exc).__name__)


_job = threading.local()


def reset_steps():
    _job.d, _job.at, _job.calls, _job.queued, _job.repo_match = {}, time.time(), 0, 0.0, "-"


def step(name):
    """Charge the time since the previous step (or reset_steps) to `name`."""
    if not hasattr(_job, "d"): reset_steps()
    now = time.time(); _job.d[name] = _job.d.get(name, 0) + now - _job.at; _job.at = now


def _pace(api):
    """Wait for this thread's turn: request starts to one API (control plane, instance plane, box ports) are GAP seconds apart over all jobs."""
    t = time.time()
    with _glocks[api]:
        time.sleep(max(0, _last.get(api, 0) + GAP - time.time())); _last[api] = time.time()
    if hasattr(_job, "d"): _job.calls += 1; _job.queued += time.time() - t


def _redact(msg):
    k = key()
    return msg.replace(k, "***") if k else msg


def _call(method, url, headers=None, body=None, timeout=60):
    _pace("control" if url.startswith(CONTROL) else "plane")
    data = json.dumps(body).encode() if body is not None else None
    try: status, raw = http(method, url, data, {"Content-Type": "application/json"} | (headers or {}), timeout)
    except Exception as e: raise RuntimeError(_redact(f"agent37 {method} {url}: {type(e).__name__}: {e}")) from None
    if status in (429, 403): refused(f"HTTP {status} on {method} {url.split('/v1')[-1][:40]}")
    text = raw.decode(errors="replace")
    try: out = json.loads(text) if text else {}
    except ValueError: out = text
    if status >= 400 and status != 404: raise RuntimeError(_redact(f"agent37 {method} {url} HTTP {status}: {str(out)[:200]}"))
    return status, out


def job_kind(job_id, brief=""):
    """Light kind for the box type choice: review (rv), scan (sweeps), docs, else build."""
    j = (job_id or "").lower()
    if j.startswith("rv") and (len(j) == 2 or not j[2].isalpha()): return "review"
    if j.split("-")[0].rstrip("0123456789") in ("doc", "docs") or kind_prefix(j, "docs"): return "docs"
    if SCAN_ID.match(j) or kind_prefix(j, "scan"): return "scan"
    body = re.sub(r"^(?:\w+:[^\n]*\n)+", "", brief or "")[:800].lower()
    for kind, pat in (("build", r"\b(implement|build|fix|add|rebuild|apply)\b"), ("scan", r"\b(scan|survey|summari[sz]e|inventory|read-only|list every|catalog)\b"), ("review", r"\b(review|verdict)\b"), ("docs", r"\b(docs?|documentation|readme)\b")):
        if re.search(pat, body): return kind
    return "build"


def _tracked_bytes(tree):
    """Sum of the blob sizes git tracks at HEAD of `tree`, in bytes; 0 when it cannot be read."""
    try:
        out = subprocess.run(["git", "-C", str(tree), "ls-tree", "-r", "-l", "HEAD"], capture_output=True, text=True, timeout=120).stdout
    except Exception:
        return 0
    return sum(int(c[3]) for c in (l.split() for l in out.splitlines()) if len(c) > 3 and c[3].isdigit())


def box_type(job_id="job", brief="", run="", tree=None):
    """Instance type for this job from the config agent37.box_types (light kinds default, builds vm); heavy."""
    kinds = cfg("box_types") or {}
    kind = job_kind(job_id, brief)
    text = "\n".join(x for x in (brief, run) if x)
    if tree and _tracked_bytes(tree) > cfg("big_tree_bytes"): return "vm"
    if kind in ("review", "scan", "docs") and re.search(
            r"\b(?:full|whole|entire|long|heavy|slow)\s+(?:test\s+suite|tests?|build|profile)\b|\btest\s+suite\b|"
            r"\b(?:cargo|npm|uv|go|make|cmake|bun)\s+(?:run\s+)?(?:build|test|bench)\b|\bpytest\b", text or "", re.I):
        return "vm"
    t = kinds.get(kind, kinds.get("build", "vm"))
    return t if t in ("default", "vm", "performance") else "vm"


def touch(did):
    if did in ACTIVE: ACTIVE[did] = time.time()


def create(job_id="job", fresh=False, env=None, btype=None, repo=None, private=False, public_only=False, tree=None):
    """Create one fresh instance (Idempotency-Key = job id) and poll until running (120 s cap), returning i."""
    try:
        did = _create(job_id, fresh, env, btype, repo, public_only, tree)
        _remember(did, repo, private); return did
    except Exception as e:
        if key(): alert(f"agent37 box create failed for {job_id}: {type(e).__name__}: {e}")
        raise


def _create(job_id="job", fresh=False, env=None, btype=None, repo=None, public_only=False, tree=None):
    k = key()
    if not k: raise RuntimeError("agent37 unavailable: no key in the file site.agent37_key names")
    reset_steps()
    if env: fresh = True
    want = btype if btype in ("default", "vm", "performance") else box_type(job_id, tree=tree)
    if not fresh and (did := _pool_take(want, repo, public_only)):
        step("create"); return did
    if repo: _job.repo_match = "miss"
    idem = re.sub(r"[^A-Za-z0-9_-]", "_", f"{job_id}-{time.time_ns()}")
    tpls = {"default": cfg("default_template"), "vm": cfg("template"), "performance": cfg("template")}
    stock = {k: settings.SETTINGS["agent37." + k][0] for k in ("default_template", "template")}
    fb = {"default": stock["default_template"], "vm": stock["template"], "performance": stock["template"]}
    cur, tpl, fell = want, tpls[want], False

    def vm_fallback():
        nonlocal cur, tpl, fell
        if cur == "default" and not fell and not HALT[0]:
            cur, tpl, fell = "vm", tpls["vm"], True; return True
        return False

    while True:
        for tries in range(10):
            try:
                body = {"template": tpl, "type": cur, "resources": cfg("resources"), "auto_sleep": True, "idle_timeout_seconds": cfg("idle_timeout_s"), "auto_delete_seconds": cfg("auto_delete_s")}
                if env: body["env"] = {str(a): str(b) for a, b in env.items()}
                status, d = _call("POST", f"{CONTROL}/v1/instances", {"Authorization": f"Bearer {k}", "Idempotency-Key": f"{idem}-{tpl}-{cur}"}, body)
                if status == 404 and tpl != fb[cur]: tpl = fb[cur]; continue
                break
            except RuntimeError as e:
                if "instance_limit_reached" in str(e):
                    if tries == 9: raise
                    _pool_drain(); time.sleep(30); continue
                if vm_fallback(): continue
                if tpl != fb[cur] and not HALT[0]: tpl = fb[cur]; continue
                raise
        if status == 404:
            if vm_fallback(): continue
            raise RuntimeError(f"agent37 POST instances HTTP 404 template {tpl}")
        did = d.get("id")
        if not did: raise RuntimeError(f"agent37 POST instances HTTP {status}: no instance id")
        status = d.get("status", "")
        LIVE.add(did); BORN[did] = time.time(); BTYPE[did] = cur
        if env: SECRET.add(did)
        _event(did, "create", BORN[did]); _peak(len(LIVE)); _save()
        deadline, why = time.time() + 120, ""
        while status != "running":
            if status == "failed": why = f"agent37 instance {did} failed"; break
            if time.time() > deadline: why = f"agent37 instance {did} not running after 120s (status {status})"; break
            time.sleep(3)
            try: status = _call("GET", f"{CONTROL}/v1/instances/{did}", {"Authorization": f"Bearer {k}"})[1].get("status", "")
            except Exception as e: why = f"agent37 instance {did} poll failed: {e}"; break
        if not why: step("create"); return did
        try: delete(did)
        except Exception as exc:
            log.debug("agent37 failed-create delete failed did=%s: %s", did, type(exc).__name__)
        if vm_fallback(): continue
        raise RuntimeError(why)


def delete(did):
    if not (k := key()): return False
    try:
        status, _ = _call("DELETE", f"{CONTROL}/v1/instances/{did}", {"Authorization": f"Bearer {k}"})
        if status != 404: _event(did, "delete")
    except Exception as e:
        if not getattr(_quiet_delete, "on", False): alert(f"agent37 box delete failed for {did}: {type(e).__name__}: {e}")
        raise
    LIVE.discard(did); SECRET.discard(did); BTYPE.pop(did, None); ACTIVE.pop(did, None); REPOS.pop(did, None); TAINT.discard(did); _gone.add(did); _save()
    return status != 404


def _exec_response(did, cmd, timeout, env=None):
    touch(did)
    if not (k := key()): raise RuntimeError("agent37 unavailable: no key in the file site.agent37_key names")
    body = {"command": "bash -c " + shlex.quote(cmd)}
    if env: body["env"] = {str(a): str(b) for a, b in env.items()}
    _, d = _call("POST", f"{PLANE}/v1/instances/{did}/exec", {"X-Agent37-Key": k}, body, timeout=min(timeout, 880) + 60)
    if not isinstance(d, dict) or "exit_code" not in d: raise RuntimeError("agent37 exec: unexpected response")
    return d


def _exec(did, cmd, timeout, env=None):
    return _exec_response(did, cmd, timeout, env).get("stdout", "")


CACHE, CACHE_MIN = "/var/tmp/swarm-cache", 50_000_000
WAIT_S = 240
LAUNCH_WAIT = 40
PIDF = "/tmp/swarm-job.pid"
REAP = (f'p=$(cat {PIDF} 2>/dev/null); if [ -n "$p" ] && {{ [ ! -e /proc/$p ] || grep -q /tmp/bg /proc/$p/cmdline; }}; '
        f'then pkill -9 -s $p; fi; rm -f {PIDF}; ')


def _marked(out, code=0):
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    return code, (m[-1] if m else out)


def _done(out):
    return _marked(out[11:]) if out.startswith("swarm-done\n") else None


def _rc(v):
    try: return int(v)
    except (TypeError, ValueError): return 0


def bg_wait(did, n, end):
    """Wait for the detached job n until it ends or the clock passes end (then it is killed, result 124); its marked output."""
    fails = 0
    while (left := end - time.time()) > 0:
        w = max(1, int(min(WAIT_S, left)))
        try:
            r = _exec(did, f"for i in $(seq {w}); do test -f {n}.done && {{ echo swarm-done; tail -c 400000 {n}.out; break; }}; sleep 1; done", w + 30)
            if (got := _done(r)) is not None: return _bg_code(did, n), got[1]
            fails = 0
        except RuntimeError:
            if (fails := fails + 1) >= 3 or HALT[0]: raise
            time.sleep(5)
    return _marked(_exec(did, f"test -f {n}.done || {{ {REAP}}}; tail -c 400000 {n}.out; test -f {n}.done || echo '<<<124>>>'", 60), _bg_code(did, n))


def bg_state(did, n):
    """What the box knows of the detached job n: done, running, dead (its process is gone, no result) or none (never started here)."""
    return _marked(_exec(did, f"if test -f {n}.done; then s=done; elif ! test -f {n}.sh; then s=none; elif kill -0 $(cat {PIDF}) 2>/dev/null; then s=running; else s=dead; fi; echo \"<<<$s>>>\"", 60))[1].strip()


def drs(did, cmd, timeout=300, env=None, bg=None):
    """One command, same return shape as sandbox.drs: (exit_code, text between the last <<< >>> or full stdout); a non-zero or marker-less end appends df -h and free -m to the job's output file, and a marker-less direct end carries them in the text. bg: the detached job's file stem, for a caller that must find it again."""
    if timeout <= 500 and not bg:
        r = _exec_response(did, cmd, timeout, env=env)
        out = r.get("stdout") or ""
        m = re.findall(r"<<<(.*?)>>>", out, re.S)
        code = _rc(r.get("exit_code"))
        text = m[-1] if m else out + (r.get("stderr") or "")
        return code, (_diag(did, text) if (code or not m) else text)
    n = bg or f"/tmp/bg{time.time_ns()}"
    launch = (f"echo {base64.b64encode(cmd.encode()).decode()} | base64 -d > {n}.sh; setsid bash -c 'bash {n}.sh > {n}.out 2>&1; c=$?; echo $c > {n}.code; {{ [ $c -ne 0 ] || ! grep -q \">>>\" {n}.out; }} && {{ df -h; free -m; }} >> {n}.out 2>&1; touch {n}.done' > /dev/null 2>&1 < /dev/null & echo $! > {PIDF}; for i in $(seq {LAUNCH_WAIT}); do test -f {n}.done && {{ echo swarm-done; tail -c 400000 {n}.out; exit; }}; sleep 1; done; echo started")
    end = time.time() + timeout
    got = _done(_exec(did, launch, 60, env=env))
    code, text = (bg_wait(did, n, end) if got is None else (_bg_code(did, n), got[1]))
    return code, text


def _bg_code(did, n):
    """The exit code the detached wrapper recorded for job n (124 while it never finished); 0 when unknown."""
    try:
        out = _exec(did, f'c=""; [ -f {n}.code ] && c=$(cat {n}.code 2>/dev/null); [ -f {n}.done ] || c=124; echo "<<<${{c:-0}}>>>"', 30)
    except Exception:
        return 0
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    try: return int((m[-1] if m else "").strip() or 0)
    except ValueError: return 0


def _diag(did, text):
    """df -h and free -m from the box, appended to a command that died or lost its marker; the text alone when the box cannot answer."""
    try:
        r = _exec_response(did, "df -h; free -m", 60)
        more = (r.get("stdout") or "").rstrip()
    except Exception:
        return text
    return text + "\n" + more if more.strip() else text


def _upload(did, path, f, size):
    """PUT the file in PART-sized pieces to a short-lived receiver on the box (the edge checks X-Agent37-Key and does not pass it on);
    returns the byte count on the box, read by the call that stops the receiver."""
    script = base64.b64encode(RECEIVER.encode()).decode()
    drs(did, f"p=$(cat /tmp/rx.pid 2>/dev/null); grep -q 'rx[.]py' /proc/$p/cmdline 2>/dev/null && kill $p && sleep 1; echo {script} | base64 -d > /tmp/rx.py; nohup python3 /tmp/rx.py {path} {size} {PORT} > /tmp/rx.log 2>&1 < /dev/null & echo $! > /tmp/rx.pid; sleep 2; echo '<<<>>>'", 60)
    off, got = 0, ""
    try:
        while c := f.read(PART):
            touch(did)
            _pace("ports")
            if HALT[0]: raise RuntimeError(f"upload size not reached: agent37 halted ({HALT[0]})")
            try: code, _ = http("PUT", f"https://{did}-{PORT}.agent37.app/{off}", c, {"X-Agent37-Key": key(), "Content-Type": "application/octet-stream"}, 600)
            except Exception as e: raise RuntimeError(f"upload size not reached: agent37 {type(e).__name__} at byte {off}") from None
            if code in (429, 403):
                refused(f"HTTP {code} on upload"); raise RuntimeError(f"upload size not reached: agent37 HTTP {code} at byte {off}")
            if code >= 400: raise RuntimeError(f"upload size not reached: agent37 HTTP {code} at byte {off}")
            off += len(c)
    finally:
        try: got = drs(did, f"p=$(cat /tmp/rx.pid 2>/dev/null); grep -q 'rx[.]py' /proc/$p/cmdline 2>/dev/null && kill $p; rm -f /tmp/rx.py /tmp/rx.pid /tmp/rx.log; echo '<<<'$(wc -c < {path})'>>>'", 60)[1].strip()
        except Exception as exc:
            log.debug("agent37 upload receiver cleanup failed did=%s: %s", did, type(exc).__name__)
    return got


def put(did, path, data):
    """Upload raw bytes or a file (pathlib.Path) in up to 3 byte-count-verified attempts: small data as bas."""
    touch(did)
    size = data.stat().st_size if isinstance(data, pathlib.Path) else len(data)
    if size > DIRECT:
        for i in range(3):
            try:
                with (open(data, "rb") if isinstance(data, pathlib.Path) else io.BytesIO(data)) as f: got = _upload(did, path, f, size)
                if got == str(size): return True
                if HALT[0]: raise RuntimeError(f"upload size not reached: agent37 halted ({HALT[0]})")
            except RuntimeError:
                if i == 2 or HALT[0]: raise
        return False
    if isinstance(data, pathlib.Path): data = data.read_bytes()
    b = base64.b64encode(data).decode()
    for _ in range(3):
        if len(b) <= CHUNK:
            if drs(did, f"printf %s '{b}' | base64 -d > {path}; echo '<<<'$(wc -c < {path})'>>>'", 120)[1].strip() == str(len(data)): return True
            continue
        drs(did, f"rm -f {path}.b64; echo '<<<>>>'", 60)
        for i in range(0, len(b), CHUNK):
            drs(did, f"printf %s '{b[i:i + CHUNK]}' >> {path}.b64; echo '<<<>>>'", 120)
        got = drs(did, f"base64 -d {path}.b64 > {path} && rm {path}.b64; echo '<<<'$(wc -c < {path})'>>>'", 120)[1]
        if got.strip() == str(len(data)): return True
    return False


def _status_dl(did, path, nbytes):
    """One STATUS line when a result download starts, so a finished job is not silent while its bytes copy back."""
    try:
        history.append(history.status_file(_paths.ROOT), time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), f"box-{did}", "-", "start", f"result download {path} {nbytes} B")
    except OSError:
        pass


def _port_get(did, path, size):
    """Download raw bytes over the box port in PART-sized ranged GETs, byte-count checked; raises on any miss."""
    script = base64.b64encode(SENDER.encode()).decode()
    off, chunks = 0, []
    try:
        drs(did, f"p=$(cat /tmp/sx.pid 2>/dev/null); grep -q 'sx[.]py' /proc/$p/cmdline 2>/dev/null && kill $p && sleep 1; echo {script} | base64 -d > /tmp/sx.py; nohup python3 /tmp/sx.py {shlex.quote(path)} {PORT} > /tmp/sx.log 2>&1 < /dev/null & echo $! > /tmp/sx.pid; sleep 2; echo '<<<>>>'", 60)
        while off < size:
            touch(did)
            _pace("ports")
            if HALT[0]: raise RuntimeError(f"download size not reached: agent37 halted ({HALT[0]})")
            want = min(PART, size - off)
            headers = {"X-Agent37-Key": key(), "Range": f"bytes={off}-{off + want - 1}"}
            try:
                status, body = http("GET", f"https://{did}-{PORT}.agent37.app/", None, headers, min(600, 120 + size // 20000))
            except Exception as e:
                raise RuntimeError(f"agent37 {type(e).__name__} at byte {off}") from None
            if status in (429, 403):
                refused(f"HTTP {status} on download"); raise RuntimeError(f"download size not reached: agent37 HTTP {status} at byte {off}")
            if status >= 400 or len(body) != want:
                raise RuntimeError(f"agent37 HTTP {status} at byte {off}: got {len(body)} of {want} bytes")
            chunks.append(body); off += len(body)
    finally:
        try:
            drs(did, f"p=$(cat /tmp/sx.pid 2>/dev/null); grep -q 'sx[.]py' /proc/$p/cmdline 2>/dev/null && kill $p; rm -f /tmp/sx.py /tmp/sx.pid /tmp/sx.log; echo '<<<>>>'", 60)
        except Exception as exc:
            log.debug("agent37 download sender cleanup failed did=%s: %s", did, type(exc).__name__)
    got = b"".join(chunks)
    if len(got) != size: raise RuntimeError(f"download size not reached: agent37 got {len(got)} of {size} bytes")
    return got


def get(did, path):
    """Download raw bytes: small files inline, big ones over the box port with the chunked base64 exec path as fallback."""
    got = box_reply(drs, did, f"base64 -w0 {path} > {path}.b64; n=$(wc -c < {path}.b64); printf '<<<%s:' $n; [ $n -le {CHUNK} ] && {{ cat {path}.b64; rm -f {path}.b64; }}; echo '>>>'", 120, f"download of {path}")
    size, _, first = got.partition(":")
    if (size := reply_size(size, f"download of {path}")) <= CHUNK: return base64.b64decode(first)
    raw = size_reply(drs, did, f"printf '<<<%s>>>' $(wc -c < {path})", 120, f"size of {path}")
    if raw > DIRECT:
        _status_dl(did, path, raw)
        try:
            data = _port_get(did, path, raw)
            try: drs(did, f"rm -f {path}.b64; echo '<<<>>>'", 60)
            except Exception as exc: log.debug("agent37 result copy cleanup failed: %s", type(exc).__name__)
            return data
        except Exception as exc:
            log.debug("agent37 port download failed for %s, chunked fallback: %s", path, type(exc).__name__)
    parts = []
    for i in range(0, size, CHUNK):
        last = i + CHUNK >= size
        parts.append(drs(did, f"printf '<<<'; tail -c +{i + 1} {path}.b64 | head -c {CHUNK}; printf '>>>'" + (f"; rm -f {path}.b64" if last else ""), 120)[1])
    return base64.b64decode("".join(parts))


def _peak(n):
    """Peak concurrent boxes, kept in a flat file for the hourly receipt."""
    p = HERE / ".a37_peak"
    try: old = int(p.read_text() or 0)
    except (OSError, ValueError): old = 0
    if n > old: p.write_text(str(n))


def sweep(max_age_s):
    """Orphan sweep: delete every box older than max_age_s that this process does not own and return the id."""
    if not (k := key()): return []
    _pool_purge()
    _, d = _call("GET", f"{CONTROL}/v1/instances", {"Authorization": f"Bearer {k}"})
    gone, failed = [], []
    for i in (d or {}).get("data", []):
        if i["id"] not in LIVE and time.time() - i.get("created", time.time()) > max_age_s:
            _quiet_delete.on = True
            try: delete(i["id"]); gone.append(i["id"])
            except Exception as e: failed.append(i["id"]); alert(f"agent37 orphan {i['id']} could not be deleted: {type(e).__name__}: {e}")
            finally: _quiet_delete.on = False
    _sweep_sched["failed"] = failed
    if gone:
        with open(HERE / ".a37_orphans", "a") as f: f.write(f"{int(time.time())} {' '.join(gone)}\n")
    return gone


def sweep_interval(misses=None):
    """Orphan sweep interval in seconds: about 30 min, doubling after each empty sweep up to 6 h."""
    misses = int(_sweep_sched.get("misses", 0)) if misses is None else int(misses)
    return min(SWEEP_MAX_S, max(SWEEP_BASE_S, int(cfg("sweep_s") or SWEEP_BASE_S)) * (2 ** max(0, misses)))


def sweep_due(max_age_s, now=None):
    """Run one orphan sweep when the care timer is due; back off while empty and reset on a delete or a fai."""
    now = time.time() if now is None else now
    if now < float(_sweep_sched.get("next", 0)): return None
    try: gone = sweep(max_age_s)
    except Exception:
        _sweep_sched.update(misses=int(_sweep_sched.get("misses", 0)) + 1, next=now + sweep_interval()); raise
    _sweep_sched["misses"] = 0 if gone or _sweep_sched.get("failed") else int(_sweep_sched.get("misses", 0)) + 1
    _sweep_sched["next"] = now + sweep_interval()
    return gone


_SU = "S=$(command -v sudo || true); export DEBIAN_FRONTEND=noninteractive; "
_APT = "$S apt-get update -qq && $S apt-get install -y -qq"
UV = "(command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh) >> $L 2>&1; "
UV_CACHE_DIR = "$HOME/.cache/uv"
BOOTS = {
    "node": _SU + f"command -v npm >/dev/null || ({_APT} nodejs npm) >/dev/null 2>&1; command -v ffmpeg >/dev/null || ({_APT} ffmpeg) >/dev/null 2>&1; (npx -y playwright install --with-deps chromium) >/dev/null 2>&1",
    "tests": _SU + f"command -v tmux >/dev/null || ({_APT} tmux jq shellcheck) >/dev/null 2>&1",
    "make": _SU + f"command -v make >/dev/null || ({_APT} make) >/dev/null 2>&1",
}


def kinds(cmd):
    """Bootstrap kinds a run command needs: node/film (node, npx, npm, render, ffmpeg), shell tests (tests/."""
    return [k for k, pat in (("node", r"\b(node|npx|npm|render|ffmpeg|playwright)\b"), ("tests", r"tests?/|tmux|\btest-"), ("make", r"\bmake\b")) if re.search(pat, cmd)]


def manifest_boot(w):
    """Shell run in the uploaded repo dir w: install what the repo's manifests name, log it to /tmp/manifes."""
    return (_SU + f"cd {w}; L=/tmp/manifest.log; : > $L; N=0; export PATH=$HOME/.local/bin:$PATH UV_CACHE_DIR={UV_CACHE_DIR}; " f"if [ -f deps/apt.txt ]; then N=1; echo 'apt:' $(grep -v '^#' deps/apt.txt | tr '\\n' ' ') >> $L; ({_APT} $(grep -v '^#' deps/apt.txt)) >> $L 2>&1; fi; "
        f"if [ -f package.json ]; then N=1; echo npm: >> $L; command -v npm >/dev/null || ({_APT} nodejs npm) >> $L 2>&1; if [ -f package-lock.json ]; then npm ci; else npm install || npm install --legacy-peer-deps; fi >> $L 2>&1; fi; " f"if [ -f pyproject.toml ]; then N=1; echo uv-sync: >> $L; {UV}if [ -f uv.lock ]; then uv sync --frozen; else uv sync; fi >> $L 2>&1; fi; "
        f"if [ -f requirements.txt ]; then N=1; echo pip: >> $L; {UV}uv venv -q >> $L 2>&1; uv pip install -q -r requirements.txt >> $L 2>&1; fi; "
        f"if [ -f .python-version ] && [ ! -x .venv/bin/python ]; then N=1; echo uv-venv: >> $L; {UV}uv venv -q --system-site-packages >> $L 2>&1; fi; "
        "[ $N = 0 ] && echo 'no manifest' >> $L; true")


POOL, USES, BORN, BTYPE = [], {}, {}, {}
_RANK = {"default": 0, "vm": 1, "performance": 2}
_plock = threading.Lock()
REPOS, TAINT = {}, set()


def repo_key(tree_path):
    """The box cache dir name of this worktree's repo (sandbox.run_job uses it too), or ''."""
    common = subprocess.run(["git", "-C", str(tree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True).stdout.strip()
    return f"{re.sub(r'[^A-Za-z0-9._-]', '_', pathlib.Path(common).parent.name)}-{hashlib.sha1(common.encode()).hexdigest()[:8]}.git" if common else ""


def _remember(did, repo, private):
    """Record the repo a box is about to hold. A private repo, or none named (unknown), taints the box."""
    with _plock:
        if repo: REPOS.setdefault(did, set()).add(repo)
        if private or not repo: TAINT.add(did)
    _save()


def _retire(did):
    """Delete a pooled box; a failed delete drops it from LIVE so the orphan sweep retries once it is old."""
    try: delete(did)
    except Exception: LIVE.discard(did)


def _pool_drain():
    with _plock: old, POOL[:] = list(POOL), []
    for did, _ in old: _retire(did)


QUEUE_WORK = lambda: False


def _idle_limit():
    """Seconds a warm box may wait: queued briefs keep it longer, but not forever, since no lane may be able to take them."""
    return cfg("hot_idle_s") if QUEUE_WORK() else cfg("reap_idle_s")


def _pool_purge():
    hot = _idle_limit()
    with _plock: old = [e for e in POOL if time.time() - e[1] > hot]; POOL[:] = [e for e in POOL if e not in old]
    for did, _ in old: _retire(did)


def _pool_take(want="vm", repo=None, public_only=False):
    """A warm box whose type is the same as or heavier than `want` (one holding `repo` first, then the lightest fit), that still answers; else None."""
    while True:
        with _plock:
            rank = lambda e: _RANK.get(BTYPE.get(e[0], "vm"), 1)
            fits = [e for e in reversed(POOL) if rank(e) >= _RANK.get(want, 1) and not (public_only and e[0] in TAINT)]
            if not fits: return None
            did, since = cand = min(fits, key=lambda e: (repo not in REPOS.get(e[0], ()), rank(e)))
            POOL.remove(cand)
        hold = repo if repo in REPOS.get(did, ()) else None
        if time.time() - since > _idle_limit():
            _retire(did); continue
        try:
            hit = f"$(git -C {CACHE}/{hold} rev-parse -q --verify refs/heads/cache >/dev/null 2>&1 && echo hit || echo miss)" if hold else "-"
            out = drs(did, REAP + f'rm -f {KEY_FILE}; export PATH=$HOME/.opencode/bin:$HOME/.local/bin:$PATH; echo "<<<$(opencode run --help 2>&1 | grep -q -- --variant && echo ok || echo old) {hit}>>>"', 60)[1].split()
            ver, cache = (out + ["ok", "-"][len(out):])[:2]
            if ver == "old": _retire(did); continue
            if hold and cache != "hit":
                with _plock: REPOS[did].discard(hold); POOL.append(cand)
                continue
            if repo: _job.repo_match = "hit" if hold else "miss"
            USES[did] = USES.get(did, 0) + 1; return did
        except Exception as exc:
            log.debug("agent37 pool take probe failed did=%s: %s", did, type(exc).__name__)
            try: delete(did)
            except Exception as exc2:
                log.debug("agent37 pool take delete failed did=%s: %s", did, type(exc2).__name__)


def release(did):
    """After a job: clean the work area and keep the box for the next job, or delete it when old, worn or t."""
    if did in SECRET: return delete(did)
    BORN.setdefault(did, time.time()); USES[did] = USES.get(did, 0) or 1; BTYPE.setdefault(did, "vm")
    _pool_purge()
    if time.time() - BORN[did] > cfg("max_age_s") or USES[did] >= cfg("max_uses") or HALT[0] or len(POOL) >= cfg("pool_max"):
        return delete(did)
    try: drs(did, REAP + "rm -rf /tmp/job-* /tmp/*.tgz /tmp/*.patch /tmp/*.both.tar /tmp/*.both.tar.b64 /tmp/*.log /tmp/*.res /tmp/*.base /tmp/*.wip /tmp/*.idx /tmp/*.mt /tmp/*.setup /tmp/*.err /tmp/*.session.json /tmp/*.bundle /tmp/*.b64 /tmp/*.routing /tmp/bg* /tmp/swarm-reports /tmp/oc-key; echo '<<<>>>'", 300)
    except Exception: return delete(did)
    with _plock: POOL.append((did, time.time()))


KEY_FILE = "/tmp/oc-key"
_BOXES = HERE / ".a37_boxes.json"
_slock, _gone = threading.Lock(), set()
_elock = threading.Lock()


def _event(did, kind, ts=None):
    """Append one box lifetime event (create/delete) beside the persisted box list; a coverage marker starts the reliable history."""
    p = _BOXES.with_name("A37_BOXES.tsv"); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    try:
        with _elock:
            p.parent.mkdir(parents=True, exist_ok=True)
            lines = p.read_text().splitlines() if p.exists() else []
            if not any(l.split("\t")[1:2] == ["coverage"] for l in lines if l.strip()):
                lines.append(f"{iso(time.time())}\tcoverage\t-"); p.write_text("\n".join(lines) + "\n")
            with p.open("a") as fh: fh.write(f"{iso(ts if ts is not None else time.time())}\t{kind}\t{did}\n")
    except OSError: pass


def _ensure_create(did, born):
    """An adopted box with no create event gets one at its recorded birth, so its billed hours are not lost."""
    p = _BOXES.with_name("A37_BOXES.tsv")
    try:
        if p.exists() and any(len(c) >= 3 and c[2] == did and c[1] == "create" for c in (l.split("\t") for l in p.read_text().splitlines())): return
    except OSError: pass
    _event(did, "create", born)


def _alive(pid):
    """Whether a process id still exists (a box whose holder is dead may be adopted)."""
    try: os.kill(pid, 0); return True
    except ProcessLookupError: return False
    except (PermissionError, OSError): return True


def _save():
    """Persist owned boxes so a restart adopts them into the warm pool instead of leaking them; merge with other live writers (merge_train)
    and replace atomically so one writer never drops another's; keyed-env boxes carry a never-pool flag; the holder pid keeps a restart
    from adopting a box another live process is still testing on."""
    with _slock:   # the snapshot is taken under the lock: an older one written last would drop a keyed flag or bring back a deleted box
        data = {d: [BORN.get(d, time.time()), USES.get(d, 1), int(d in SECRET), BTYPE.get(d, "vm"), sorted(REPOS.get(d, ())), int(d in TAINT), os.getpid()] for d in list(LIVE)}
        gone = set(_gone); lockp = _BOXES.with_name(_BOXES.name + ".lock"); tmp = _BOXES.with_name(f".{_BOXES.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(lockp, "a") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                try: boxes = json.loads(_BOXES.read_text())
                except (OSError, ValueError): boxes = {}
                if not isinstance(boxes, dict): boxes = {}
                for d in gone: boxes.pop(d, None)
                boxes.update(data); tmp.write_text(json.dumps(boxes)); os.replace(tmp, _BOXES); _gone.difference_update(gone)
        except OSError: pass
        finally:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass


def _load(keep=()):
    """Adopt the boxes a previous process left into the warm pool; those in keep still run a job: owned, not pooled, not deleted."""
    try: boxes = json.loads(_BOXES.read_text())
    except (OSError, ValueError): return
    for d, rec in boxes.items():
        holder = rec[6] if len(rec) > 6 else None
        if holder not in (None, os.getpid()) and _alive(holder): continue   # another live process (merge train) still holds it
        born, uses = rec[0], rec[1]; _ensure_create(d, born)
        if len(rec) > 2 and rec[2] and d in keep: SECRET.add(d)
        elif len(rec) > 2 and rec[2]:
            try: delete(d)
            except Exception as exc:
                log.debug("agent37 stale keyed box delete failed did=%s: %s", d, type(exc).__name__)
            continue
        BTYPE[d] = rec[3] if len(rec) > 3 else "vm"
        if len(rec) > 4: REPOS[d] = set(rec[4])
        if len(rec) < 6 or rec[5]: TAINT.add(d)
        LIVE.add(d); BORN[d] = born; USES[d] = uses
        if d not in keep: POOL.append((d, time.time()))
    for e in POOL[:max(0, len(POOL) - cfg("pool_max"))]:
        try: delete(e[0]); POOL.remove(e)
        except Exception as exc:
            log.debug("agent37 pool trim delete failed did=%s: %s", e[0], type(exc).__name__)


STALL_S, REVIEW_STALL_S, POLL_S, OC_TMP = 300, 900, 30, "/tmp"   # opencode: no new output for STALL_S (work) or REVIEW_STALL_S (rv reviews) and no live child = stalled; tests shrink these and OC_TMP


BOX_TOKENS = """import json, os, sqlite3, sys
t0 = int(sys.argv[1])
c = sqlite3.connect("file:" + os.path.expanduser("~/.local/share/opencode/opencode.db") + "?mode=ro", uri=True)
q = "SELECT coalesce(sum(tokens_input),0), coalesce(sum(tokens_output+tokens_reasoning),0), coalesce(sum(tokens_cache_read+tokens_cache_write),0) FROM session WHERE time_created>=?"
try:
    s = "SELECT sum(o), sum(d) FROM (SELECT coalesce(json_extract(data,'$.tokens.output'),0)+coalesce(json_extract(data,'$.tokens.reasoning'),0) o, json_extract(data,'$.time.completed')-json_extract(data,'$.time.created') d FROM message WHERE time_created>=? AND json_extract(data,'$.role')='assistant') WHERE o>0 AND d>0"
    o, d = c.execute(s, (t0 * 1000,)).fetchone()
    if d: print("box-speed tps=%.2f t0=%d" % (o * 1000 / d, t0))
except sqlite3.Error: pass
x = dict(cr=0, cw=0, reason=0, model="-", variant="-", gen_ms=0, gen_tok=0, write_ms=0, write_tok=0, ttft_ms=0)
try:   # mirrors speed.net_ms/gen_stats: tool time out, messages under 200 ms left dropped
    x["cr"], x["cw"], x["reason"] = c.execute("SELECT coalesce(sum(tokens_cache_read),0), coalesce(sum(tokens_cache_write),0), coalesce(sum(tokens_reasoning),0) FROM session WHERE time_created>=?", (t0 * 1000,)).fetchone()
    m = json.loads(c.execute("SELECT model FROM session WHERE time_created>=? ORDER BY time_created DESC LIMIT 1", (t0 * 1000,)).fetchone()[0])
    if m.get("id") in (None, "", "auto"):   # a router alias: the model its last answer names
        r = c.execute("SELECT json_extract(data,'$.providerID'), json_extract(data,'$.modelID') FROM message WHERE time_created>=? AND json_extract(data,'$.role')='assistant' AND coalesce(json_extract(data,'$.modelID'),'auto')!='auto' ORDER BY time_created DESC LIMIT 1", (t0 * 1000,)).fetchone()
        if r: m["providerID"], m["id"] = r
    x["model"], x["variant"] = "%s/%s" % (m.get("providerID"), m.get("id")), m.get("variant") or "-"
except Exception: pass
try:
    tools = {}
    for mid, a, b in c.execute("SELECT message_id, json_extract(data,'$.state.time.start'), json_extract(data,'$.state.time.end') FROM part WHERE json_extract(data,'$.type')='tool' AND time_created>=?", (t0 * 1000,)):
        if a and b: tools.setdefault(mid, []).append((a, b))
    for mid, o, a, b in c.execute("SELECT id, coalesce(json_extract(data,'$.tokens.output'),0)+coalesce(json_extract(data,'$.tokens.reasoning'),0), json_extract(data,'$.time.created'), json_extract(data,'$.time.completed') FROM message WHERE time_created>=? AND json_extract(data,'$.role')='assistant'", (t0 * 1000,)):
        if not (o and a and b): continue
        busy, edge = 0, a
        for s, e in sorted(tools.get(mid, ())):
            s, e = max(s, edge), min(e, b)
            if e > s: busy, edge = busy + e - s, e
        if b - a - busy >= 200: x["gen_ms"] += b - a - busy; x["gen_tok"] += o
except Exception: pass
try:   # write speed: messages with no tool part; text/reasoning time (union) and the wait from message created to its first part
    import statistics
    tooled = {mid for (mid,) in c.execute("SELECT DISTINCT message_id FROM part WHERE json_extract(data,'$.type')='tool' AND time_created>=?", (t0 * 1000,))}
    wp, tt = {}, []
    for mid, a, b in c.execute("SELECT message_id, json_extract(data,'$.time.start'), json_extract(data,'$.time.end') FROM part WHERE json_extract(data,'$.type') IN ('text','reasoning') AND time_created>=?", (t0 * 1000,)):
        if a and b: wp.setdefault(mid, []).append((a, b))
    for mid, o, a in c.execute("SELECT id, coalesce(json_extract(data,'$.tokens.output'),0)+coalesce(json_extract(data,'$.tokens.reasoning'),0), json_extract(data,'$.time.created') FROM message WHERE time_created>=? AND json_extract(data,'$.role')='assistant'", (t0 * 1000,)):
        if mid in tooled or mid not in wp or not (o and a): continue
        busy, edge = 0, 0
        for s, e in sorted(wp[mid]):
            s = max(s, edge)
            if e > s: busy, edge = busy + e - s, e
        x["write_ms"] += busy; x["write_tok"] += o; tt.append(min(s for s, _ in wp[mid]) - a)
    if tt: x["ttft_ms"] = int(statistics.median(tt))
except Exception: pass
calls = ""
try:
    # Count tool parts even when their timing is missing. No session means no measurement.
    count = c.execute("SELECT count(*) FROM part WHERE session_id IN (SELECT id FROM session WHERE time_created>=?) AND json_extract(data,'$.type')='tool'", (t0 * 1000,)).fetchone()[0]
    if c.execute("SELECT 1 FROM session WHERE time_created>=? LIMIT 1", (t0 * 1000,)).fetchone():
        calls = " tool_calls=%d" % count
except sqlite3.Error: pass
ti, to, cache = c.execute(q, (t0 * 1000,)).fetchone()
print("box-tokens in=%d out=%d cache=%d cr=%d cw=%d reason=%d model=%s variant=%s gen_ms=%d gen_tok=%d t0=%d" % (ti, to, cache, x["cr"], x["cw"], x["reason"], "".join(x["model"].split()), "".join(x["variant"].split()), x["gen_ms"], x["gen_tok"], t0) + calls + " write_ms=%d write_tok=%d ttft_ms=%d" % (x["write_ms"], x["write_tok"], x["ttft_ms"]))
"""   # last lines of a box job's output (after cat): its opencode.db dies with the box, so telemetry reads speed (as speed.messages counts it) and tokens from the log


def opencode_cmd(model, brief, stall=None, variant=None, keyed=False, config="{}"):
    """Shell run on the box for one opencode job; exit status is opencode's, or 124 when the watchdog kills a run whose output stopped growing (a live but idle child, e.g. a hung tool, does not count as progress)."""
    b64 = lambda t: base64.b64encode(t.encode()).decode()
    out, bp, stall, poll = "$D/oc.out", "$D/brief.txt", (stall or STALL_S), POLL_S   # D: a fresh dir per run
    oc_cfg = f"export OPENCODE_CONFIG_CONTENT={shlex.quote(config)}; "   # pools.pool_config: names the key's variable, never the key
    auth = "unset OPENCODE_API_KEY; " if keyed else f"export OPENCODE_API_KEY=$(cat {KEY_FILE}); rm -f {KEY_FILE}; "
    logenv = "export OPENCODE_PRINT_LOGS=1 OPENCODE_LOG_LEVEL=ERROR; "
    args = " ".join(shlex.quote(a) for a in opencode_args(model, variant))
    ensure = f"opencode run --help 2>&1 | grep -q -- --variant || {{ rm -f $HOME/.opencode/bin/opencode; npm install -g --prefix $HOME/.opencode opencode-ai@{cfg('opencode_version')} >/dev/null 2>&1; }}; " if variant else ""
    return (f"{auth}{logenv}export PATH=$HOME/.opencode/bin:$HOME/.local/bin:$PATH; {oc_cfg}command -v opencode >/dev/null || (curl -fsSL https://opencode.ai/install | bash) >/dev/null 2>&1; "
            f"{ensure}T0=$(date +%s); D=$(mktemp -d {OC_TMP}/oc.XXXXXX); echo {b64(brief)} | base64 -d > {bp}; (opencode {args} \"$(cat {bp})\" > {out} 2>&1 & P=$!; S=0; L=0; X=0; CL=-1; "
            f"while kill -0 $P 2>/dev/null; do sleep {poll}; Z=$(stat -c %s {out}); if grep -qE '^timestamp=.* level=ERROR .*message=\"stream error\"' {out}; then kill -9 $P; X=1; break; fi; "
            f"if [ \"$Z\" != \"$L\" ]; then S=0; elif [ \"$Z\" = \"$L\" ] || [ \"$Z\" -le 400 ]; then S=$((S+{poll})); fi; C=0; for c in $(pgrep -P $P 2>/dev/null); do t=$(awk '{{print $14+$15}}' /proc/$c/stat 2>/dev/null); C=$((C+${{t:-0}})); done; [ \"$C\" != \"$CL\" ] && S=0; CL=$C; L=$Z; "
            f"[ $S -ge {stall} ] && {{ kill -9 $P; echo stalled-no-output; X=124; break; }}; done; [ $X = 0 ] && {{ wait $P; X=$?; }}; cat {out}; python3 -c \"$(echo {b64(BOX_TOKENS)} | base64 -d)\" $T0 2>/dev/null; rm -rf $D; exit $X)")


def watch(job, wall, reused, boot, bal0, btype=None):
    """One line per job in AGENT37_WATCH.log: wall s, box reuse, box type, bootstrap s, balance n."""
    try:
        if time.time() - _bal["at"] > 600: _bal["at"] = 0   # one billing call per 10 min, not per job
        b = balance()
    except Exception: b = None
    steps = getattr(_job, "d", {}); boot = steps.get("boot", boot)   # this job's own, not the last one any thread set
    more = "".join(f" {k}={v:.0f}" for k, v in steps.items()) + (f" calls={_job.calls} queued={_job.queued:.0f}" if steps else "")
    with open(HERE / "AGENT37_WATCH.log", "a") as f: f.write(f"{time.strftime('%H:%MZ', time.gmtime())}\t{job}\twall={wall:.0f}s\treuse={'y' if reused else 'n'}\ttype={btype or box_type(job)}\trepo={getattr(_job, 'repo_match', '-')}\tboot={boot:.0f}s\tbalance={b}" + (f"\tsteps_s:{more}" if more else "") + "\n")
