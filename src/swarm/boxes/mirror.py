"""The box's same-path mirror (box/mirror_sync.py writes it, box/samepaths.sh links it into each job's private home):
whether one host path reads the same on the box. Nothing is assumed: no manifest read from the box means nothing is mirrored."""
import contextlib, fcntl, hashlib, json, os, pathlib, re, shlex, subprocess, sys, time
from swarm.core.config import git_process
from swarm.core import pools, settings

HOOK, CONF = "/etc/security/namespace.d/samepaths.sh", "/etc/security/namespace.conf"
JOBCTL = "/usr/local/sbin/jobctl"
TTL_S = 120


def root():
    """The mirror's directory on the box (sandbox.ssh.mirror); "" when there is none."""
    return str(settings.get("sandbox.ssh.mirror")).rstrip("/")


def lane_may(lane):
    """The mirror holds private repos and unpublished branches: only a lane that may read private code gets it."""
    L = pools.LANES.get(lane)
    return bool(L) and not L[2]


_manifest_read = {}   # the last manifest read per target; it stands while an expired one is re-read and while the box is full
_manifest_epoch = 0

def manifest_epoch():
    """Changes when a manifest read completes, so pin caches recompute a pin taken from a never-read manifest."""
    return _manifest_epoch

def manifest(ssh):
    """{"repos": {rel: {"head", "refs"}}, "files": {rel: sha256}} from a box that answers, has the home hook, keeps the mirror closed
    to other users and has the jobctl that grants it per lease; else {}. Capacity is offload's job, not the manifest's."""
    global _manifest_epoch
    if not root(): return {}
    if hasattr(ssh, "cached_probe"):
        key = (*ssh._ssh_base(), root())
        def read():
            global _manifest_epoch
            m = _read_manifest(ssh)
            _manifest_read[key] = m
            _manifest_epoch += 1
            return m
        last = _manifest_read.get(key)   # taken before the probe starts, so this call never races its own read
        m = ssh.cached_probe(("mirror", *key), read, TTL_S)
        val = last if m is None else m
        return val if isinstance(val, dict) else {}
    return _read_manifest(ssh)


def _read_manifest(ssh):
    try:
        r = ssh._ssh(None, [f"test -x {HOOK} && grep -q '# samepaths$' {CONF} && grep -q mirror-grant {JOBCTL} && case $(stat -c %a {shlex.quote(root())}) in *0) cat {shlex.quote(root())}/MANIFEST.json ;; *) false ;; esac"], "mirror manifest", timeout=20)
        m = json.loads(r.stdout) if r.returncode == 0 else {}
    except (RuntimeError, ValueError):
        m = {}
    return m if isinstance(m, dict) else {}


def _git(repo, *a, data=None):
    """Return a failed process on timeout so callers can inspect its status."""
    try: return git_process(repo, *a, input=data, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired): return subprocess.CompletedProcess(a, 1, "", "")


def unchanged(repo, commit, sub):
    """sub (a file or folder of repo) is on disk exactly what commit holds, with nothing untracked beside it."""
    tracked = sub == "." or _git(repo, "ls-tree", "--name-only", commit, "--", sub).stdout.strip()
    if not tracked or _git(repo, "diff", "--quiet", commit, "--", sub).returncode != 0: return False
    extra = _git(repo, "ls-files", "--others", "--exclude-standard", "--", sub)
    return extra.returncode == 0 and not extra.stdout.strip()


def refs_cover(repo, refs, text):
    """Every branch and commit of repo that text names is on the box at the same tip or inside a mirrored branch."""
    host = dict(l.split(" ", 1)[::-1] for l in _git(repo, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads").stdout.splitlines())
    words = set(w.strip("./-") for w in re.findall(r"[\w./-]+", text))
    words |= {x for w in words for x in w.split("..")}
    if any(n in words and refs.get(n) != sha for n, sha in host.items()): return False
    for x in set(re.findall(r"\b[0-9a-f]{7,40}\b", text)):
        if _git(repo, "cat-file", "-e", x + "^{commit}").returncode: continue
        r = _git(repo, "rev-list", "-1", "--ignore-missing", "--stdin", data="".join([x + "\n", *(f"^{s}\n" for s in set(refs.values()))]))
        if r.returncode or r.stdout.strip(): return False
    return True


def holds(ssh, path, top, text, home):
    """path (under home) reads the same on the box: the job's own tree (linked in by prelude()), a mirrored repo or file."""
    m = manifest(ssh)
    if not m: return False
    if top and path.is_relative_to(top):
        return unchanged(top, "HEAD", str(path.relative_to(top)))
    rel = str(path.relative_to(home))
    if want := m.get("files", {}).get(rel):
        try: return hashlib.sha256(path.read_bytes()).hexdigest() == want
        except OSError: return False
    for r, info in m.get("repos", {}).items():
        repo = home / r
        if path.is_relative_to(repo):
            return unchanged(repo, info["head"], str(path.relative_to(repo))) and refs_cover(repo, info["refs"], text)
    return False


def prelude(ssh, top, home):
    """Shell for the start of a box job, run in its tree: the host's path of that repo (and ~ of it) names the job tree."""
    top = pathlib.Path(top or "/")
    if not manifest(ssh) or not top.is_relative_to(home) or top == home: return ""
    q = shlex.quote(str(top.relative_to(home)))
    return (f'for h in {shlex.quote(str(home))}/{q} "$HOME"/{q}; do if [ -L "$h" ] || [ ! -e "$h" ]; then '
            'mkdir -p "$(dirname "$h")" && ln -sfn "$PWD" "$h"; fi; done 2>/dev/null; ')


def entries(text):
    """Listed (kind, rel) pairs of the mirror list; bad, nested or non-relative entries are refused."""
    out = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"): continue
        kind, rel = line.split(maxsplit=1)
        if kind not in ("repo", "file") or rel.startswith("/") or ".." in rel.split("/") or "'" in rel: raise SystemExit(f"bad mirror entry: {line}")
        out.append((kind, rel.strip()))
    rels = [r for _, r in out]
    if any(a != b and b.startswith(a + "/") for a in rels for b in rels): raise SystemExit("mirror entries may not nest")
    return out


def _refs(repo):
    try:
        r = subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return sorted(r.stdout.splitlines()) if r.returncode == 0 else None


def _head(repo):
    try: r = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError): return None
    return r.stdout.strip() or None if r.returncode == 0 else None


def sync_signature(list_path, home):
    """What a sync would send: each listed repo's branches and each listed file's content, None when unreadable."""
    out = {}
    for kind, rel in entries(pathlib.Path(list_path).read_text()):
        p = pathlib.Path(home) / rel
        if kind == "repo":
            out[f"repo:{rel}"] = {"refs": _refs(p), "head": _head(p)} if p.is_dir() and not p.is_symlink() else None
        else:
            try:
                if p.is_symlink(): v = "symlink:" + os.readlink(p)
                elif p.is_file():
                    with open(p, "rb") as fh: v = "sha256:" + hashlib.file_digest(fh, "sha256").hexdigest()
                elif p.exists(): v = "other"
                else: v = "missing"
            except OSError: v = None
            out[f"file:{rel}"] = v
    return out


def sync_needed(state_path, signature):
    """True when signature differs from the last recorded successful send (missing or corrupt state counts as changed)."""
    try:
        saved = json.loads(pathlib.Path(state_path).read_text())
    except (OSError, ValueError):
        return True
    return not isinstance(saved, dict) or saved.get("signature") != signature


def sync_record(state_path, signature, now=None):
    """Atomically record a successful send's signature."""
    p = pathlib.Path(state_path); p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"at": int(time.time() if now is None else now), "signature": signature}, sort_keys=True) + "\n")
    os.replace(tmp, p)

COOLDOWN_S = 1800

def sync_recent(state_path, now=None):
    """True when a successful send was recorded less than COOLDOWN_S ago."""
    try: saved = json.loads(pathlib.Path(state_path).read_text()); at = saved.get("at") if isinstance(saved, dict) else None
    except (OSError, ValueError): return False
    return isinstance(at, (int, float)) and (time.time() if now is None else now) - at < COOLDOWN_S


@contextlib.contextmanager
def sync_lock(root):
    """Non-blocking exclusive lock so two syncs never overlap; yields whether this caller got it."""
    p = pathlib.Path(root) / "mirror_sync.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


SYNC_TIMEOUT_S = 1200

def tick_sync(root, script, home=None):
    """Send the box mirror from its own transient unit when listed sources changed; the sync outlives the tick, records the signature itself; never raise."""
    listed = settings.path("sandbox.ssh.mirror_list")
    if not listed: return
    try:
        root = pathlib.Path(root)
        sig = sync_signature(listed, pathlib.Path(home) if home else pathlib.Path.home())
        state = root / "mirror_sync.json"
        with contextlib.suppress(OSError): print(f"mirror sync failed: {(root / 'mirror_sync.failed').read_text().strip()}", file=sys.stderr)
        if not sync_needed(state, sig) or sync_recent(state): return
        with sync_lock(root) as got:
            if not got or not sync_needed(state, sig) or sync_recent(state): return
            cmd = ["systemd-run", "--user", "--collect", "--property", f"TimeoutStartSec={SYNC_TIMEOUT_S}", "--property", f"RuntimeMaxSec={SYNC_TIMEOUT_S}", "--", sys.executable, str(script), "--from-tick", "--state-root", str(root)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if getattr(r, "returncode", 1) != 0:
                tail = (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "").strip().splitlines()
                print(f"mirror sync failed: {(' '.join(tail[-1].split()) if tail else 'launch failed')[:300]}", file=sys.stderr)
    except (Exception, SystemExit) as e:
        print(f"mirror sync failed: {' '.join(f'{type(e).__name__}: {e}'.split())[:300]}", file=sys.stderr)
