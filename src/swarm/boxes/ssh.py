"""SSH box backend. Each job leases its own unprivileged user on the box (jobctl, run by the admin account),
runs there over ssh with a private /tmp, and the user is wiped on release.
Config: the sandbox.ssh block of the routing config (host, admin, port, key, slots, lease_s); off while host is unset.
Keys in env travel only in the remote shell's stdin, never in argv, a file or a log. Reuses sandbox.run_job and sandbox_a37."""
import base64, contextlib, fcntl, os, pathlib, re, secrets, shlex, subprocess, sys, threading, time
from swarm.boxes import agent37 as sandbox_a37
from swarm.core import settings, tools

JOBCTL = "/usr/local/sbin/jobctl"
ACQUIRE_WAIT_S, ACQUIRE_STEP_S = 120.0, 10.0
class BoxFull(RuntimeError): """jobctl acquire found no free job user on the box"""
_probe = {"host": None, "at": 0.0, "ok": False}
PROBE_S = 30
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
    if not host() or reachable(): return ""
    why = _probe.get("error", "")
    return ("ssh box not ready: " if why == "jobctl missing" else "ssh box unreachable: ") + why


def reachable():
    """True while ssh answers `true` (cached briefly); off with no host."""
    h = host()
    if not h:
        _probe.update(host=None, at=0, ok=False); return False
    if _probe["host"] == h and time.time() - _probe["at"] < PROBE_S: return _probe["ok"]
    err = ""
    try:
        r = subprocess.run([*_ssh_base(), "test", "-x", JOBCTL], capture_output=True, text=True, timeout=12)
        ok = r.returncode == 0
        if not ok: err = (r.stderr.strip().splitlines() or ["jobctl missing" if r.returncode == 1 else f"ssh exit {r.returncode}"])[-1]
    except subprocess.TimeoutExpired:
        ok, err = False, "no answer within 12 s"
    except Exception as e:
        ok, err = False, str(e)
    _probe.update(host=h, at=time.time(), ok=ok, error=_placeless(err, h))
    return ok


def available():
    return bool(host()) and reachable()


def signed_in(tool):
    """Cache both answers per SSH target. Status output never reaches the runner."""
    if not tools.of(tool).box_login or not host(): return False
    key = (*_ssh_base(), "sudo", "-n", JOBCTL, "signed-in", tool)
    with _login_lock:
        until, ok = _logins.get(key, (0, False))
        if time.monotonic() < until: return ok
        try:
            ok = subprocess.run(key, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=12).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        _logins[key] = time.monotonic() + PROBE_S, ok
        return ok


def allowed(tree_path):
    """False for a denied repo: matched on the repo's path and origin url, so worktrees of it count."""
    out = [subprocess.run(["git", "-C", str(tree_path), *a], capture_output=True, text=True).stdout.strip() for a in (["rev-parse", "--path-format=absolute", "--git-common-dir"], ["config", "--get", "remote.origin.url"])]
    where = " ".join(out).lower()
    return bool(out[0]) and not any(str(d).lower() in where for d in cfg("deny"))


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


def take_slot():
    return SSH_SLOTS.acquire()


def release_slot():
    SSH_SLOTS.release()


_LIVE = None          # () -> the runner's live dir: a leased box id is recorded under live/ssh_dids until its release
DIDS_FILE = "ssh_dids"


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


def _done(out):
    return _marked(out[11:]) if out.startswith("swarm-done\n") else None


def _marked(out, code=0):
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    return code, (m[-1] if m else out)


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
            time.sleep(5)   # a release that failed leaves the id recorded, so the next runner start gives it back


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
            failed.append(did)
    with _edit_ids(p) as now: now[:] = [i for i in now if i not in released]   # a lease recorded meanwhile stays
    return len(released), failed


MAX_IN = None
BOOTS = sandbox_a37.BOOTS
manifest_boot = sandbox_a37.manifest_boot
kinds = sandbox_a37.kinds
opencode_cmd = sandbox_a37.opencode_cmd
opencode_args = sandbox_a37.opencode_args
