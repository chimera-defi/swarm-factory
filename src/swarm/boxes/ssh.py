"""SSH box backend. Each job leases its own unprivileged user on the box (jobctl, run by the admin account),
runs there over ssh with a private /tmp, and the user is wiped on release.
Config: the sandbox.ssh block of the routing config (host, admin, port, key, slots, lease_s); off while host is unset.
Keys in env travel only in the remote shell's stdin, never in argv, a file or a log. Reuses sandbox.run_job and sandbox_a37."""
import logging
import base64, contextlib, fcntl, logging, math, os, pathlib, re, secrets, shlex, subprocess, sys, threading, time
from swarm.boxes import agent37 as sandbox_a37
from swarm.boxes.agent37 import _done, _marked
from swarm.core import settings, tools

JOBCTL = "/usr/local/sbin/jobctl"
ACQUIRE_WAIT_S, ACQUIRE_STEP_S = 120.0, 10.0
class BoxFull(RuntimeError): """jobctl acquire found no free job user on the box"""
_probe = {"host": None, "at": 0.0, "ok": False}
PROBE_S = 30
log = logging.getLogger(__name__)
LOGIN_SLOW_S, LOGIN_MAX_S = 20.0, 150.0
LOAD_READ_S, LOAD_REFRESH_S = 5.0, 20.0
RESTART_EVERY_S = 600.0
_restart_next = {}                            # host -> monotonic clock of the next allowed restart
_restart_lock = threading.Lock()
_logins = {}
_login_lock = threading.Lock()


def cfg(k):
    """sandbox.ssh.<k> of the config; text where a number belongs reads as the default."""
    default, v = settings.SETTINGS[f"sandbox.ssh.{k}"][0], settings.get(f"sandbox.ssh.{k}")
    if not isinstance(default, int): return v
    try: return max(0, int(v))
    except (TypeError, ValueError): return default


def host():
    return str(cfg("host") or "").strip()


def _target(user=None):
    h = host().split("@")[-1]
    return f"{user or cfg('admin')}@{h}"


def _opts():
    key = str(pathlib.Path(str(cfg("key"))).expanduser())
    return ["-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30", "-o", "StrictHostKeyChecking=accept-new", "-o", "IdentitiesOnly=yes"]


def _ssh_base(user=None):   # LogLevel=ERROR: the login banner hid every real error
    return ["ssh", "-o", "LogLevel=ERROR", *_opts(), "-p", str(cfg("port")), _target(user)]


def _lease(did):
    """The job user and lease token a box id holds: ids are <user>.<lease token>.<job>."""
    parts = str(did).split(".", 2)
    if len(parts) < 2 or not re.fullmatch(r"job[0-9]+", parts[0]) or not re.fullmatch(r"[0-9a-f]+", parts[1]):
        raise RuntimeError(f"not an ssh box id: {did}")
    return parts[0], parts[1]


def _user(did):
    """The job user a box id holds: ids are <user>.<lease token>.<job>."""
    return _lease(did)[0]


def _placeless(line, h):
    """ssh's message without the host name or any address: status lines are read and shared."""
    name = h.split("@")[-1]
    line = re.sub(r"\S+@[^\s:]+|\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,}\b", "<box>", line.strip())
    return line.replace(name, "<box>")[:160]


def down():
    """Why the configured box is not usable, from the last probe; "" when it answers or none is set."""
    if host(): _retry_pending()
    if not host() or reachable(): return ""
    return cached_down()


def cached_down():
    """Placement diagnostics must never trigger the administrative probe."""
    if not host(): return ""
    if _probe["host"] != host() or time.time() - _probe["at"] >= PROBE_S or _probe["ok"]:
        return "" if load_reading() else "ssh load unavailable"
    why = _probe.get("error", "")
    return ("ssh box not ready: " if why == "jobctl missing" else "ssh box unreachable: ") + why


def _logind_cause():
    """True when systemd-logind is the sick part of a slow login: loginctl fails or hangs on the box."""
    try:
        r = subprocess.run([*_ssh_base(), "timeout", "5", "loginctl", "list-sessions"], capture_output=True, text=True, timeout=15)
        return r.returncode != 0
    except subprocess.TimeoutExpired:
        return True
    except Exception:
        return False


def _restart_logind(h):
    """sudo systemctl restart systemd-logind on the box, at most once per 10 minutes; one log line per call."""
    with _restart_lock:
        due = _restart_next.get(h, 0.0)
        if time.monotonic() < due:
            log.warning("ssh box %s: logind restart skipped, %d s left of the 10-minute hold", _placeless(h, h), int(due - time.monotonic()))
            return
        _restart_next[h] = time.monotonic() + RESTART_EVERY_S
    try:
        r = subprocess.run([*_ssh_base(), "sudo", "-n", "systemctl", "restart", "systemd-logind"], capture_output=True, timeout=60)
        if r.returncode == 0:
            log.warning("ssh box %s: slow login, logind restarted", _placeless(h, h))
        else:
            log.warning("ssh box %s: slow login, logind restart refused (exit %d)", _placeless(h, h), r.returncode)
    except Exception as e:
        why = type(e).__name__ if isinstance(e, subprocess.TimeoutExpired) else _clean_msg(str(e))
        log.warning("ssh box %s: slow login, logind restart failed: %s", _placeless(h, h), why)


def _slow_login(h, ok, took):
    """A login slower than LOGIN_SLOW_S: evidence first, restart only then, one log line each time."""
    if took <= LOGIN_SLOW_S: return
    if not ok and took >= LOGIN_MAX_S:
        log.warning("ssh box %s: no login within %d s, nothing restarted", _placeless(h, h), int(LOGIN_MAX_S)); return
    if not _logind_cause():
        log.warning("ssh box %s: slow login (%.0f s) but logind answers, nothing restarted", _placeless(h, h), took); return
    _restart_logind(h)


def reachable():
    """True while ssh answers `true` (cached briefly); off with no host."""
    h = host()
    if not h:
        _probe.update(host=None, at=0, ok=False); return False
    if _probe["host"] == h and time.time() - _probe["at"] < PROBE_S: return _probe["ok"]
    err = ""
    t0 = time.monotonic()
    no_login = False
    try:
        r = subprocess.run([*_ssh_base(), "test", "-x", JOBCTL], capture_output=True, text=True, timeout=LOGIN_MAX_S)
        ok = r.returncode == 0
        if not ok: err = (r.stderr.strip().splitlines() or ["jobctl missing" if r.returncode == 1 else f"ssh exit {r.returncode}"])[-1]
    except subprocess.TimeoutExpired:
        ok, err, no_login = False, f"no answer within {int(LOGIN_MAX_S)} s", True
    except Exception as e:
        ok, err = False, str(e)
    took = time.monotonic() - t0
    _probe.update(host=h, at=time.time(), ok=ok, error=_placeless(err, h))
    if host() == h:
        if no_login:
            log.warning("ssh box %s: no login at all within %d s, cannot restart anything", _placeless(h, h), int(LOGIN_MAX_S))
        else:
            _slow_login(h, ok, took)
        _retry_pending()
    return ok


def available():
    """Placement never runs a reachability probe or retries leases inline."""
    row = load_reading()
    return bool(row and row["load"] + row["inflight"] + 1 <= row["cores"])


def admit_why():
    """Why the ssh box does not admit a job now: 'unavailable' (host unset), 'unreachable', 'no reading', or 'full by load' with the numbers."""
    if not host():
        return "ssh box unavailable (host unset)"
    row = load_reading()
    if row is None:
        down = cached_down()
        if down:
            if "unreachable" in down or "not ready" in down: return down
            return "ssh box no reading" if down == "ssh load unavailable" else f"ssh box unreachable: {down}"
        return "ssh box no reading"
    if row["load"] + row["inflight"] + 1 > row["cores"]:
        return f"ssh box full by load (load {row['load']:.2f}, inflight {row['inflight']}, cores {row['cores']}, slots {cfg('slots')})"
    return "ssh box unavailable"


SSH_FULL_LOAD = 1.0   # load per core at or over which the free server counts as full for ordering


def takes_new_job():
    """A reachable server with a free slot is tried before a billed box even at load/core >= SSH_FULL_LOAD; the load ceiling still refuses the reservation itself. Placement never probes inline: a cold or changed host answers through the load poller or stays closed, as admission already does."""
    if not host() or not slot_free(): return False
    if _probe.get("host") == host() and time.time() - _probe.get("at", 0) < PROBE_S and _probe.get("ok"): return True
    return cached_down() == ""


def cached_probe(key, read, ttl):
    """Start one background read on a miss. Never serve a stale permission."""
    def refresh():
        value = None
        try: value = read()
        finally:
            with _login_lock: _logins[key] = time.monotonic() + ttl, value

    with _login_lock:
        until, value = _logins.get(key, (0, None))
        if time.monotonic() < until: return value
        _logins[key] = float("inf"), None
        threading.Thread(target=refresh, daemon=True).start()
    return None


_signin_read = {}   # the last answer read per target; it stands while an expired one is re-read


def signed_in(tool):
    """Cache both answers per SSH target. Status output never reaches the runner.
    Only a read "not signed in" blocks: a target never read yet does not send a job to the host."""
    if not tools.of(tool).box_login or not host(): return False
    key = (*_ssh_base(), "sudo", "-n", JOBCTL, "signed-in", tool)
    def read():
        try:
            ok = subprocess.run(key, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=12).returncode == 0
        except (OSError, subprocess.TimeoutExpired): ok = False
        _signin_read[key] = ok
        return ok
    last = _signin_read.get(key)   # taken before the probe starts, so this call never races its own read
    ok = cached_probe(key, read, PROBE_S)
    return (last if ok is None else ok) is not False


_ALLOWED = {}   # (path, origin url, deny list) -> (read at, answer): claim asks per brief and per lane
ALLOWED_TTL = 60

def allowed(tree_path):
    """False for a denied repo: matched on the repo's path and origin url, so worktrees of it count.
    The cache is keyed on the current origin url, so a repo whose origin remote changed to a denied value is never
    answered from a cached allow: the changed origin is a different key and is re-read."""
    deny = tuple(cfg("deny"))
    origin = subprocess.run(["git", "-C", str(tree_path), "config", "--get", "remote.origin.url"], capture_output=True, text=True).stdout.strip()
    key = (str(tree_path), origin, deny)
    hit = _ALLOWED.get(key)
    if hit and time.time() - hit[0] < ALLOWED_TTL: return hit[1]
    common = subprocess.run(["git", "-C", str(tree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True).stdout.strip()
    out = [common, origin]
    where = " ".join(out).lower()
    ok = bool(out[0]) and not any(str(d).lower() in where for d in deny)
    if len(_ALLOWED) > 2000: _ALLOWED.clear()
    _ALLOWED[key] = (time.time(), ok)
    return ok


def denied(path):
    """True when the deny list matches this path, or, inside a git repo, its common dir or origin url.
    allowed() answers False for any path outside a git repo, so a plain file needs this: its own path is matched too."""
    p = pathlib.Path(path)
    out = [subprocess.run(["git", "-C", str(p.parent), *a], capture_output=True, text=True).stdout.strip() for a in (["rev-parse", "--path-format=absolute", "--git-common-dir"], ["config", "--get", "remote.origin.url"])]
    where = " ".join([str(p), *out]).lower()
    return any(str(d).lower() in where for d in cfg("deny"))


class _Slots:
    """Hard cap on concurrent jobs on the box from the routing config sandbox.ssh.slots."""
    def __init__(self):
        self.cv, self.held = threading.Condition(), 0

    def free(self):
        return self.held < cfg("slots")

    def acquire(self):
        with self.cv:
            if self.held >= cfg("slots"): return False
            self.held += 1; return True

    def release(self):
        with self.cv:
            if self.held: self.held -= 1
            self.cv.notify_all()


SSH_SLOTS = _Slots()


def slot_free():
    return SSH_SLOTS.free()


_load_lock = threading.RLock()
_load = {}


def _read_load(target):
    """Verify jobctl and read both numbers on the same connection."""
    try:
        r = subprocess.run([*target, f"test -x {JOBCTL} && cat /proc/loadavg && nproc"],
                           capture_output=True, text=True, timeout=LOAD_READ_S)
        avg, count = r.stdout.strip().splitlines()
        load, cores = float(avg.split()[0]), int(count)
        if not r.returncode and math.isfinite(load) and load >= 0 and cores > 0:
            return load, cores
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired): pass
    return None


def _load_refresh(target):
    result = _read_load(target)
    with _load_lock:
        if _load.get("target") != target: return
        _load.update(at=time.monotonic(), result=result)


def _load_loop(target):
    while _load.get("thread") is threading.current_thread() and host() and tuple(_ssh_base()) == target:
        start = time.monotonic()
        _load_refresh(target)
        time.sleep(max(0, LOAD_REFRESH_S - (time.monotonic() - start)))


def load_reading():
    """Start a poller on first use or target change. Cold and failed reads close admission."""
    if not host(): return None
    target = tuple(_ssh_base())
    with _load_lock:
        if _load.get("target") != target or not _load["thread"].is_alive():
            thread = threading.Thread(target=_load_loop, args=(target,), daemon=True)
            _load.update(target=target, thread=thread, result=None)
            thread.start()
        if not _load["result"] or time.monotonic() - _load["at"] > LOAD_REFRESH_S + LOAD_READ_S:
            return None
        load, cores = _load["result"]
        return dict(load=load, cores=cores, inflight=SSH_SLOTS.held)


def reserve_start():
    """Atomically recheck headroom and take a slot, even after racing ready() calls."""
    # Preparation can outlast several samples. Keep one unit per lease until release.
    with _load_lock, SSH_SLOTS.cv:
        return available() and take_slot()


def take_slot():
    return SSH_SLOTS.acquire()


def release_slot():
    SSH_SLOTS.release()


_LIVE = None          # () -> the runner's live dir: a leased box id is recorded under live/ssh_dids until its release
DIDS_FILE = "ssh_dids"
PENDING_FILE = "ssh_release_pending"


def set_live(get):
    """The runner hands over its live dir (read at call time, so a test's reassignment counts)."""
    global _LIVE
    _LIVE = get


def _dids_path():
    if _LIVE is None:
        m = sys.modules.get("run")   # the wired runner, when nothing called set_live
        if m is None or not hasattr(m, "ROOT"): return None
        d = pathlib.Path(m.ROOT) / "live"
    else:
        try: d = _LIVE()
        except Exception: return None
    return pathlib.Path(d) / DIDS_FILE if d else None


def _read_ids(p):
    try: return [l for l in p.read_text().splitlines() if l.strip()]
    except OSError: return []


@contextlib.contextmanager
def _edit_ids(p):
    """The recorded ids, to change in place: read, changed and written back under one file lock, since other swarm processes write the same file."""
    with open(p.with_name(p.name + ".lock"), "a") as lock:   # closing it lets go
        fcntl.flock(lock, fcntl.LOCK_EX)
        ids = _read_ids(p); before = list(ids)
        yield ids
        if ids == before: return
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text("".join(i + "\n" for i in ids)); os.replace(tmp, p)


def _record(did):
    p = _dids_path()
    if p is None or not p.parent.is_dir(): return
    with _edit_ids(p) as ids:
        if did not in ids: ids.append(did)


def _unrecord(did):
    p = _dids_path()
    if p is None or not p.parent.is_dir(): return
    with _edit_ids(p) as ids:
        if did in ids: ids.remove(did)


def _pending_path():
    p = _dids_path()
    return p.parent / PENDING_FILE if p else None


def _read_pending(p):
    try: return [l.split() for l in p.read_text().splitlines() if l.strip()]
    except OSError: return []


def _write_pending(p, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text("".join(" ".join(row) + "\n" for row in rows))
    os.replace(tmp, p)


@contextlib.contextmanager
def _edit_pending(p):
    """The pending release rows, changed in place under one file lock, like _edit_ids."""
    with open(p.with_name(p.name + ".lock"), "a") as lock:   # closing it lets go
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = _read_pending(p); before = [list(r) for r in rows]
        yield rows
        if rows == before: return
        _write_pending(p, rows)


def record_pending(user, token):
    """A release that failed keeps its user and token until jobctl takes it back."""
    p = _pending_path()
    if p is None: return
    p.parent.mkdir(parents=True, exist_ok=True)
    with _edit_pending(p) as rows:
        if any(row[:2] == [user, token] for row in rows): return
        rows.append([user, token, str(time.time())])


def _retry_pending():
    """Every failed release is retried with its own user and token until success or lease expiry."""
    p = _pending_path()
    if p is None or not p.exists(): return 0
    before = dict(_probe)
    now = time.time()
    window = int(cfg("lease_s") or 10800)
    with _edit_pending(p) as pending:
        for row in pending:
            if len(row) == 2: row.append(str(now))
        rows = list(pending)
    ok, done = set(), 0
    for user, token, at in rows:
        if now - float(at) > window:
            ok.add((user, token))
            continue
        try:
            _jobctl("release", user, token, timeout=60); done += 1; ok.add((user, token))
        except Exception as exc: logging.getLogger(__name__).debug("jobctl release failed: %s", type(exc).__name__)
    try:
        with _edit_pending(p) as now:
            now[:] = [r for r in now if tuple(r[:2]) not in ok]
    finally:
        _probe.clear(); _probe.update(before)
    return done


def _ssh(did, argv, what, data=None, timeout=120):
    """One ssh call as the job user, with its lease token first; admin calls (did None) carry no token.
    An unreachable box marks the probe so the next job goes elsewhere."""
    user, token = (None, None) if did is None else _lease(did)
    argv = argv if token is None else [token, *argv]
    try:
        r = subprocess.run([*_ssh_base(user), *argv], input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ssh box {what} timed out") from None
    except Exception as e:
        _probe.update(host=host(), at=time.time(), ok=False)
        raise RuntimeError(f"ssh box unreachable: {type(e).__name__}: {_clean_msg(e)}") from None
    if r.returncode == 255:
        _probe.update(host=host(), at=time.time(), ok=False)
        raise RuntimeError("ssh box unreachable: " + (_clean_msg(r.stderr.decode(errors="replace")) or "ssh exit 255"))
    return r


def _sh(script):
    """A bash -c argv that survives ssh, which joins its arguments into one remote shell line."""
    return ["bash", "-c", shlex.quote(script)]


def _jobctl(*args, timeout=180):
    r = _ssh(None, ["sudo", "-n", JOBCTL, *args], args[0], timeout=timeout)
    if r.returncode != 0:
        msg = f"ssh box {args[0]} failed: " + _clean_msg(r.stderr.decode(errors="replace"))
        raise BoxFull(msg) if r.returncode == 3 and args[0] == "acquire" else RuntimeError(msg)
    return r.stdout.decode(errors="replace").strip()


def create(job_id="job", env=None, mirror=False, stop=None, login=None, **kw):
    """Lease a wiped, unprivileged job user for this job; the id carries the user and the lease token."""
    if not host(): raise RuntimeError("ssh box unavailable: sandbox.ssh.host is unset")
    _retry_pending()
    if login and not tools.of(login).box_login: raise ValueError("unsupported login")
    grants = ["mirror"] if mirror else []
    if login: grants = ["mirror" if mirror else "-", login]
    token = secrets.token_hex(8); deadline = time.monotonic() + ACQUIRE_WAIT_S
    while True:
        try:
            user = _jobctl("acquire", str((cfg("pools") or ["swarm"])[0]), str(cfg("lease_s")), token, *grants); break
        except BoxFull:
            if stop and stop(): raise
            left = deadline - time.monotonic()
            if left <= 0: raise
            until = time.monotonic() + min(ACQUIRE_STEP_S, left)
            while time.monotonic() < until:
                if stop and stop(): raise
                time.sleep(min(0.5, until - time.monotonic()))
    did = f"{user}.{token}.{job_id}"
    _record(did)   # a restart that kills us mid-job must still find this lease and give it back
    _user(did)
    return did


def _clean_msg(s, limit=200):
    return " ".join(str(s).split())[:limit]


# The command runs in its own session so that at the time limit it is killed and what it wrote still comes back.
_WATCH = """D=$(mktemp -d /tmp/bg.XXXXXX) || exit 97
echo {cmd} | base64 -d > $D/c
({exports}exec /usr/bin/setsid bash $D/c) > $D/out 2>&1 < /dev/null & P=$!   # job env never reaches the watchdog
end=$((SECONDS + {timeout}))
while kill -0 $P 2>/dev/null && [ $SECONDS -lt $end ]; do sleep 0.2; done
if kill -0 $P 2>/dev/null; then pkill -9 -s $P; df -h >> $D/out 2>&1; free -m >> $D/out 2>&1; cat $D/out; echo; echo '<<<124>>>'; rm -rf $D; exit 124; fi
wait $P; R=$?; if [ $R -ne 0 ]; then df -h >> $D/out 2>&1; free -m >> $D/out 2>&1; fi; cat $D/out; rm -rf $D; exit $R
"""


def _diag(did, text):
    """df -h and free -m from the box, appended to a command that kept its markers and failed; the text alone when the box cannot answer."""
    before = dict(_probe)
    try:
        r = _ssh(did, _sh("df -h; free -m"), "diagnostics", timeout=60)
        more = r.stdout.decode(errors="replace").rstrip()
    except Exception:
        _probe.update(before)
        return text
    return text + "\n" + more if more.strip() else text


def drs(did, cmd, timeout=300, env=None, bg=None):
    """One remote bash command, same return shape as sandbox.drs; past timeout the exit code and the last <<<>>> are 124.
    env arrives only in this call's stdin script (shell env), never on the box's disk. bg: the detached job's file stem,
    for a caller that must find it again after its runner died: the job keeps running detached and bg_wait collects it."""
    env = env or {}
    bad = [str(k) for k in env if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))]
    if bad: raise RuntimeError(f"ssh box cannot set env names: {', '.join(bad)[:100]}")
    exports = "".join(f"export {k}={shlex.quote(str(v))}; " for k, v in env.items())
    if bg:
        n = bg
        script = exports + cmd
        launch = (f"umask 077; echo {base64.b64encode(script.encode()).decode()} | base64 -d > {n}.sh; setsid bash -c 'bash {n}.sh > {n}.out 2>&1; c=$?; echo $c > {n}.code; touch {n}.done' > /dev/null 2>&1 < /dev/null & "
                  f"for i in $(seq {LAUNCH_WAIT}); do test -f {n}.done && {{ echo swarm-done; tail -c 400000 {n}.out; exit; }}; sleep 1; done; echo started")
        r = _ssh(did, ["bash", "-s"], "launch", data=launch.encode(), timeout=LAUNCH_WAIT + 30)
        out = r.stdout.decode(errors="replace")
        got = _done(out)
        code, text = (bg_wait(did, n, time.time() + timeout) if got is None else (_bg_code(did, n), got[1]))
        return code, text
    script = _WATCH.format(exports=exports, cmd=base64.b64encode(cmd.encode()).decode(), timeout=max(1, int(timeout)))
    r = _ssh(did, ["bash", "-s"], "command", data=script.encode(), timeout=timeout + 60)
    out = r.stdout.decode(errors="replace")
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    text = m[-1] if m else out + r.stderr.decode(errors="replace")   # no marker: the shell died, so its error is the answer
    if m and r.returncode != 0 and not (r.returncode == 124 and m[-1].strip() == "124"):
        text = _diag(did, text)
    return r.returncode, text


LAUNCH_WAIT = 40


def _pid(n):
    """Shell words that print the detached job's processes. Found by its script name: a file with the pid was shared by the
    whole box user, so a job that ran the swarm's own tests overwrote it and looked dead."""
    return f"pgrep -u $(id -u) -f '^bash {n}[.]sh'"


def _reap(n):
    return f"p=$({_pid(n)} | head -1); s=$(ps -o sid= -p ${{p:-0}} | tr -d ' '); [ -z \"$s\" ] || pkill -9 -s $s; "


def _bg_code(did, n):
    """The exit code the detached wrapper recorded for job n (124 while it never finished); 0 when unknown."""
    try:
        r = _ssh(did, _sh(f'c=""; [ -f {n}.code ] && c=$(cat {n}.code 2>/dev/null); [ -f {n}.done ] || c=124; echo "<<<${{c:-0}}>>>"'), "code", timeout=30)
        out = r.stdout.decode(errors="replace")
    except Exception:
        return 0
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    try: return int((m[-1] if m else "").strip() or 0)
    except ValueError: return 0


LOST_S = 900   # a box silent this long is lost, and its job is run again


def bg_wait(did, n, end):
    """Wait for the detached job n until it ends or the clock passes end (then it is killed, result 124); its marked output."""
    heard = time.time()
    while (left := end - time.time()) > 0:
        if did in _LET_GO: raise RuntimeError("ssh box lease given back")
        w = max(1, int(min(60, left)))
        try:
            r = _ssh(did, _sh(f"for i in $(seq {w}); do test -f {n}.done && {{ echo swarm-done; tail -c 400000 {n}.out; break; }}; sleep 1; done"), "wait", timeout=w + 30)
            if r.returncode: raise RuntimeError("ssh box refused the wait")   # a lease that is gone, not an answer
            out = r.stdout.decode(errors="replace")
            heard = time.time()
        except Exception:
            if time.time() - heard > LOST_S: raise   # the job is detached and runs on: a busy box may not answer for minutes
            time.sleep(5)
            continue
        if (got := _done(out)) is not None: return _bg_code(did, n), got[1]
    r = _ssh(did, _sh(f"test -f {n}.done || {{ {_reap(n)}}}; tail -c 400000 {n}.out; test -f {n}.done || echo '<<<124>>>'"), "end", timeout=90)
    return _marked(r.stdout.decode(errors="replace"), _bg_code(did, n))


def bg_state(did, n):
    """What the box knows of the detached job n: done, running, dead (its process is gone, no result) or none (never started here)."""
    r = _ssh(did, _sh(f"if test -f {n}.done; then s=done; elif ! test -f {n}.sh; then s=none; elif {_pid(n)} >/dev/null; then s=running; else s=dead; fi; echo \"<<<$s>>>\""), "state", timeout=60)
    m = re.findall(r"<<<(.*?)>>>", r.stdout.decode(errors="replace"), re.S)
    return (m[-1] if m else "").strip()


def put(did, path, data):
    """Upload raw bytes or a file (pathlib.Path)."""
    if isinstance(data, pathlib.Path): data = data.read_bytes()
    r = _ssh(did, ["cat > " + shlex.quote(str(path))], "upload", data=data, timeout=600)
    if r.returncode != 0: raise RuntimeError(f"ssh box upload failed: {path}: {_clean_msg(r.stderr.decode(errors='replace'))}")
    return True


def get(did, path):
    """Download raw bytes."""
    r = _ssh(did, ["cat " + shlex.quote(str(path))], "download", timeout=600)
    if r.returncode != 0: raise RuntimeError(f"ssh box download failed: {path}: {_clean_msg(r.stderr.decode(errors='replace'))}")
    return r.stdout


_CLEANED = set()
_LET_GO = set()   # jobs this process is done with, also when the box did not confirm it


def cleanup(did):
    """Kill everything the job left and wipe its user's home and temp dirs; the box's reaper covers a lost call."""
    m = re.match(r"(job[0-9]+)\.([0-9a-f]+)\.", str(did))
    if not m: return
    _LET_GO.add(did)
    if did in _CLEANED: _unrecord(did); return   # delete() already released it in this process
    user, token = m.groups()
    for _ in range(2):
        try:
            _jobctl("release", user, token); _unrecord(did); _CLEANED.add(did); return
        except RuntimeError:
            time.sleep(5)
    record_pending(user, token)   # retried by the next readiness check or lease operation


def delete(did):
    cleanup(did); return True


def release_leftovers(live_dir=None, keep=()):
    """Runner start: give back every ssh box lease a dead runner left recorded (jobctl release user token),
    except the ones a recorded job still runs on (keep): their takeover after a restart needs the lease.
    A release that fails keeps the id recorded for the next start; an id whose token no longer holds the user drops out."""
    if not host() or not reachable(): return 0, []
    p = pathlib.Path(live_dir) / DIDS_FILE if live_dir else _dids_path()
    if p is None or not p.exists(): return 0, []
    ids = [i for i in _read_ids(p) if i not in keep]
    released, failed = [], []
    for did in ids:
        m = re.match(r"(job[0-9]+)\.([0-9a-f]+)\.", str(did))
        if not m: continue
        try:
            _jobctl("release", m.group(1), m.group(2)); released.append(did)
        except Exception:
            failed.append(did); record_pending(m.group(1), m.group(2))
    with _edit_ids(p) as now: now[:] = [i for i in now if i not in released]   # a lease recorded meanwhile stays
    return len(released), failed


MAX_IN = None
BOOTS = sandbox_a37.BOOTS
manifest_boot = sandbox_a37.manifest_boot
kinds = sandbox_a37.kinds
opencode_cmd = sandbox_a37.opencode_cmd
opencode_args = sandbox_a37.opencode_args
