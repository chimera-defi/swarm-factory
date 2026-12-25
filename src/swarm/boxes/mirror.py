"""The box's same-path mirror (box/mirror_sync.py writes it, box/samepaths.sh links it into each job's private home):
whether one host path reads the same on the box. Nothing is assumed: no manifest read from the box means nothing is mirrored."""
import hashlib, json, pathlib, re, shlex, subprocess, time
from swarm.core import pools

ROOT, HOOK, CONF = "/srv/swarm-mirror", "/etc/security/namespace.d/samepaths.sh", "/etc/security/namespace.conf"
JOBCTL = "/usr/local/sbin/jobctl"
TTL_S = 120
_seen = {"at": 0.0, "host": None, "m": {}}


def lane_may(lane):
    """The mirror holds private repos and unpublished branches: only a lane that may read private code gets it."""
    L = pools.LANES.get(lane)
    return bool(L) and not L[2]


def manifest(ssh):
    """{"repos": {rel: {"head", "refs"}}, "files": {rel: sha256}} from a box that answers, has the home hook, keeps the mirror closed
    to other users and has the jobctl that grants it per lease; else {}."""
    if not ssh.available(): return {}
    if _seen["host"] == ssh.host() and time.time() - _seen["at"] < TTL_S: return _seen["m"]
    try:
        r = ssh._ssh(None, [f"test -x {HOOK} && grep -q '# samepaths$' {CONF} && grep -q mirror-grant {JOBCTL} && case $(stat -c %a {ROOT}) in *0) cat {ROOT}/MANIFEST.json ;; *) false ;; esac"], "mirror manifest", timeout=20)
        m = json.loads(r.stdout) if r.returncode == 0 else {}
    except (RuntimeError, ValueError):
        m = {}
    _seen.update(at=time.time(), host=ssh.host(), m=m if isinstance(m, dict) else {})
    return _seen["m"]


def _git(repo, *a, data=None):
    try: return subprocess.run(["git", "-C", str(repo), *a], input=data, capture_output=True, text=True, timeout=60)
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
