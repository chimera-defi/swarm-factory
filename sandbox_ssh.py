"""SSH box backend. Each job leases its own unprivileged user on the box (jobctl, run by the admin account),
runs there over ssh with a private /tmp, and the user is wiped on release.
Config: the sandbox.ssh block of the routing config (host, admin, port, key, slots, lease_s); off while host is unset.
Keys in env travel only in the remote shell's stdin, never in argv, a file or a log. Reuses sandbox.run_job and sandbox_a37."""
import base64, json, pathlib, re, secrets, shlex, subprocess, threading, time
import routing
from swarm.boxes import agent37 as sandbox_a37

DEFAULTS = {"host": "", "admin": "agents", "port": 22, "key": "~/.ssh/id_ed25519", "slots": 1, "lease_s": 7200}
JOBCTL = "/usr/local/sbin/jobctl"
_cfg = {"m": 0, "d": {}}
_probe = {"host": None, "at": 0.0, "ok": False}
PROBE_S = 30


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


def _user(did):
    """The job user a box id holds: ids are <user>.<lease token>.<job>."""
    u = str(did).split(".", 1)[0]
    if not re.fullmatch(r"job[0-9]+", u): raise RuntimeError(f"not an ssh box id: {did}")
    return u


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


# Repos that never go to the persistent shared box (money, trading, personal or holdout data); sandbox.ssh.deny replaces the list.
DENY = ["ibkr", "broker", "wallet", "trading", "crypto", "secrets"]   # generic; an installation lists its repos in sandbox.ssh.deny


def allowed(tree_path):
    """False for a denied repo: matched on the repo's path and origin url, so worktrees of it count."""
    out = [subprocess.run(["git", "-C", str(tree_path), *a], capture_output=True, text=True).stdout.strip() for a in (["rev-parse", "--path-format=absolute", "--git-common-dir"], ["config", "--get", "remote.origin.url"])]
    where = " ".join(out).lower()
    return bool(out[0]) and not any(str(d).lower() in where for d in (_load().get("deny") or DENY))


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


def _ssh(user, argv, what, data=None, timeout=120):
    """One ssh call as user; an unreachable box marks the probe so the next job goes elsewhere."""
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
    if r.returncode != 0: raise RuntimeError(f"ssh box {args[0]} failed: " + _clean_msg(r.stderr.decode(errors="replace")))
    return r.stdout.decode(errors="replace").strip()


def create(job_id="job", env=None, **kw):
    """Lease a wiped, unprivileged job user for this job; the id carries the user and the lease token."""
    if not host(): raise RuntimeError("ssh box unavailable: sandbox.ssh.host is unset")
    token = secrets.token_hex(8)
    user = _jobctl("acquire", "swarm", str(cfg("lease_s")), token)
    did = f"{user}.{token}.{job_id}"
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
if kill -0 $P 2>/dev/null; then pkill -9 -s $P; cat $D/out; echo; echo '<<<124>>>'; rm -rf $D; exit 0; fi
wait $P; R=$?; cat $D/out; rm -rf $D; exit $R
"""


def drs(did, cmd, timeout=300, env=None):
    """One remote bash command, same return shape as sandbox.drs; past timeout the last <<<>>> is 124.
    env arrives only in this call's stdin script (shell env), never on the box's disk."""
    env = env or {}
    bad = [str(k) for k in env if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))]
    if bad: raise RuntimeError(f"ssh box cannot set env names: {', '.join(bad)[:100]}")
    exports = "".join(f"export {k}={shlex.quote(str(v))}; " for k, v in env.items())
    script = _WATCH.format(exports=exports, cmd=base64.b64encode(cmd.encode()).decode(), timeout=max(1, int(timeout)))
    r = _ssh(_user(did), ["bash", "-s"], "command", data=script.encode(), timeout=timeout + 60)
    out = r.stdout.decode(errors="replace")
    m = re.findall(r"<<<(.*?)>>>", out, re.S)
    return r.returncode, (m[-1] if m else out + r.stderr.decode(errors="replace"))   # no marker: the shell died, so its error is the answer


def put(did, path, data):
    """Upload raw bytes or a file (pathlib.Path)."""
    if isinstance(data, pathlib.Path): data = data.read_bytes()
    r = _ssh(_user(did), ["cat > " + shlex.quote(str(path))], "upload", data=data, timeout=600)
    if r.returncode != 0: raise RuntimeError(f"ssh box upload failed: {path}: {_clean_msg(r.stderr.decode(errors='replace'))}")
    return True


def get(did, path):
    """Download raw bytes."""
    r = _ssh(_user(did), ["cat " + shlex.quote(str(path))], "download", timeout=600)
    if r.returncode != 0: raise RuntimeError(f"ssh box download failed: {path}: {_clean_msg(r.stderr.decode(errors='replace'))}")
    return r.stdout


def cleanup(did):
    """Kill everything the job left and wipe its user's home and temp dirs; the box's reaper covers a lost call."""
    m = re.match(r"(job[0-9]+)\.([0-9a-f]+)\.", str(did))
    if not m: return
    user, token = m.groups()
    for _ in range(2):
        try:
            _jobctl("release", user, token); return
        except RuntimeError:
            time.sleep(5)


def delete(did):
    cleanup(did); return True


MAX_IN = None
BOOTS = sandbox_a37.BOOTS
manifest_boot = sandbox_a37.manifest_boot
kinds = sandbox_a37.kinds
opencode_cmd = sandbox_a37.opencode_cmd
opencode_args = sandbox_a37.opencode_args
