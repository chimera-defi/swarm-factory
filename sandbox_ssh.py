"""SSH box backend. Each job leases its own unprivileged user on the box (jobctl, run by the admin account),
runs there over ssh with a private /tmp, and the user is wiped on release.
Config: the sandbox.ssh block of the routing config (host, admin, port, key, slots, lease_s); off while host is unset.
Keys in env travel only in the remote shell's stdin, never in argv, a file or a log. Reuses sandbox.run_job and sandbox_a37."""
import base64, json, os, pathlib, re, secrets, shlex, subprocess, sys, threading, time
import routing
from swarm.boxes import agent37 as sandbox_a37

DEFAULTS = {"host": "", "admin": "agents", "port": 22, "key": "~/.ssh/id_ed25519", "slots": 1, "lease_s": 7200}
JOBCTL = "/usr/local/sbin/jobctl"
ACQUIRE_WAIT_S, ACQUIRE_STEP_S = 120.0, 10.0
class BoxFull(RuntimeError): """jobctl acquire found no free job user on the box"""
_cfg = {"m": 0, "d": {}}
_probe = {"host": None, "at": 0.0, "ok": False}
PROBE_S = 30
LOGIN_TOOLS = frozenset({"devin", "codex"})
_logins = {}
_login_lock = threading.Lock()


def _load():
    p = pathlib.Path(routing.PATH)
    try: m = p.stat().st_mtime
    except OSError:
        _cfg.update(m=0, d={}); return {}
    if m != _cfg["m"]:
        try:
            d = json.loads(p.read_text()).get("sandbox", {}).get("ssh", {})
        except (OSError, ValueError):
            d = {}
        _cfg.update(m=m, d=d if isinstance(d, dict) else {})
    return _cfg["d"]


def cfg(k):
    """sandbox.ssh.<k> from the routing config (hot-reloaded by mtime), else DEFAULTS."""
    v = _load().get(k, DEFAULTS[k])
    if k == "slots":
        try: return max(0, int(v))
        except (TypeError, ValueError): return DEFAULTS[k]
    if k in ("port", "lease_s"):
        try: return int(v)
        except (TypeError, ValueError): return DEFAULTS[k]
    return v if v is not None else DEFAULTS[k]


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


def reachable():
    """True while ssh answers `true` (cached briefly); off with no host."""
    h = host()
    if not h:
        _probe.update(host=None, at=0, ok=False); return False
    if _probe["host"] == h and time.time() - _probe["at"] < PROBE_S: return _probe["ok"]
    try:
        r = subprocess.run([*_ssh_base(), "test", "-x", JOBCTL], capture_output=True, text=True, timeout=12)
        ok = r.returncode == 0
    except Exception:
        ok = False
    _probe.update(host=h, at=time.time(), ok=ok)
    return ok


def available():
    return bool(host()) and reachable()


def signed_in(tool):
    """Cache both answers per SSH target. Status output never reaches the runner."""
    if tool not in LOGIN_TOOLS or not host(): return False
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


# Repos that never go to the persistent shared box (money, trading, personal or holdout data); sandbox.ssh.deny replaces the list.
DENY = ["broker", "wallet", "trading", "crypto", "secrets"]   # generic; an installation lists its repos in sandbox.ssh.deny


def allowed(tree_path):
    """False for a denied repo: matched on the repo's path and origin url, so worktrees of it count."""
    out = [subprocess.run(["git", "-C", str(tree_path), *a], capture_output=True, text=True).stdout.strip() for a in (["rev-parse", "--path-format=absolute", "--git-common-dir"], ["config", "--get", "remote.origin.url"])]
    where = " ".join(out).lower()
    return bool(out[0]) and not any(str(d).lower() in where for d in (_load().get("deny") or DENY))


def denied(path):
    """True when the deny list matches this path, or, inside a git repo, its common dir or origin url.
    allowed() answers False for any path outside a git repo, so a plain file needs this: its own path is matched too."""
    p = pathlib.Path(path)
    out = [subprocess.run(["git", "-C", str(p.parent), *a], capture_output=True, text=True).stdout.strip() for a in (["rev-parse", "--path-format=absolute", "--git-common-dir"], ["config", "--get", "remote.origin.url"])]
    where = " ".join([str(p), *out]).lower()
    return any(str(d).lower() in where for d in (_load().get("deny") or DENY))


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
_LOCK = threading.Lock()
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


def _write_ids(p, ids):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text("".join(i + "\n" for i in ids))
    os.replace(tmp, p)


def _record(did):
    p = _dids_path()
    if p is None or not p.parent.is_dir(): return
    with _LOCK:
        ids = _read_ids(p)
        if did in ids: return
        ids.append(did); _write_ids(p, ids)


def _unrecord(did):
    p = _dids_path()
    if p is None or not p.parent.is_dir(): return
    with _LOCK:
        ids = _read_ids(p)
        if did not in ids: return
        ids.remove(did); _write_ids(p, ids)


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


def _jobctl(*args, timeout=180):
    r = _ssh(None, ["sudo", "-n", JOBCTL, *args], args[0], timeout=timeout)
    if r.returncode != 0:
        msg = f"ssh box {args[0]} failed: " + _clean_msg(r.stderr.decode(errors="replace"))
        raise BoxFull(msg) if r.returncode == 3 and args[0] == "acquire" else RuntimeError(msg)
    return r.stdout.decode(errors="replace").strip()


def create(job_id="job", env=None, mirror=False, stop=None, login=None, **kw):
    """Lease a wiped, unprivileged job user for this job; the id carries the user and the lease token."""
    if not host(): raise RuntimeError("ssh box unavailable: sandbox.ssh.host is unset")
    if login and login not in LOGIN_TOOLS: raise ValueError("unsupported login")
    grants = ["mirror"] if mirror else []
    if login: grants = ["mirror" if mirror else "-", login]
    token = secrets.token_hex(8); deadline = time.monotonic() + ACQUIRE_WAIT_S
    while True:
        try:
            user = _jobctl("acquire", "swarm", str(cfg("lease_s")), token, *grants); break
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
        r = _ssh(did, ["bash", "-c", "df -h; free -m"], "diagnostics", timeout=60)
        more = r.stdout.decode(errors="replace").rstrip()
    except Exception:
        _probe.update(before)
        return text
    return text + "\n" + more if more.strip() else text


def drs(did, cmd, timeout=300, env=None):
    """One remote bash command, same return shape as sandbox.drs; past timeout the exit code and the last <<<>>> are 124.
    env arrives only in this call's stdin script (shell env), never on the box's disk."""
    env = env or {}
    bad = [str(k) for k in env if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))]
    if bad: raise RuntimeError(f"ssh box cannot set env names: {', '.join(bad)[:100]}")
    exports = "".join(f"export {k}={shlex.quote(str(v))}; " for k, v in env.items())
    script = _WATCH.format(exports=exports, cmd=base64.b64encode(cmd.encode()).decode(), timeout=max(1, int(timeout)))
    r = _ssh(did, ["bash", "-s"], "command", data=script.encode(), timeout=timeout + 60)
    out = r.stdout.decode(errors="replace")
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    text = m[-1] if m else out + r.stderr.decode(errors="replace")   # no marker: the shell died, so its error is the answer
    if m and r.returncode != 0 and not (r.returncode == 124 and m[-1].strip() == "124"):
        text = _diag(did, text)
    return r.returncode, text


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


def cleanup(did):
    """Kill everything the job left and wipe its user's home and temp dirs; the box's reaper covers a lost call."""
    m = re.match(r"(job[0-9]+)\.([0-9a-f]+)\.", str(did))
    if not m: return
    user, token = m.groups()
    for _ in range(2):
        try:
            _jobctl("release", user, token); _unrecord(did); return
        except RuntimeError:
            time.sleep(5)   # a release that failed leaves the id recorded, so the next runner start gives it back


def delete(did):
    cleanup(did); return True


def release_leftovers(live_dir=None):
    """Runner start: give back every ssh box lease a dead runner left recorded (jobctl release user token).
    A release that fails keeps the id recorded for the next start; an id whose token no longer holds the user drops out."""
    if not host() or not reachable(): return 0, []
    p = pathlib.Path(live_dir) / DIDS_FILE if live_dir else _dids_path()
    if p is None or not p.exists(): return 0, []
    ids = _read_ids(p)
    kept, released, failed = [], [], []
    for did in ids:
        m = re.match(r"(job[0-9]+)\.([0-9a-f]+)\.", str(did))
        if not m:
            kept.append(did); continue
        try:
            _jobctl("release", m.group(1), m.group(2)); released.append(did)
        except Exception:
            failed.append(did); kept.append(did)
    with _LOCK:
        _write_ids(p, kept)
    return len(released), failed


MAX_IN = None
BOOTS = sandbox_a37.BOOTS
manifest_boot = sandbox_a37.manifest_boot
kinds = sandbox_a37.kinds
opencode_cmd = sandbox_a37.opencode_cmd
opencode_args = sandbox_a37.opencode_args
