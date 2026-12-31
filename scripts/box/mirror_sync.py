#!/usr/bin/env python3
"""Send what the file sandbox.ssh.mirror_list lists to your job server's read-only mirror: committed branches of listed repos and listed
files, each secret-scanned before it leaves. Run on the swarm host:  scripts/box/mirror_sync.py [--check] [--from-tick]  (--check sends nothing)."""
import base64, fcntl, hashlib, json, os, pathlib, shlex, shutil, subprocess, sys, tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
from swarm.core.paths import ROOT as STATE_ROOT
from swarm.core.secrets import scrub
from swarm.boxes.mirror import entries, sync_needed, sync_recent, sync_record, sync_signature
from swarm.boxes import mirror, ssh as sandbox_ssh
from swarm.core import settings

HOME = pathlib.Path.home()
REFUSED_SENT = 2


def gitleaks_bin():
    """gitleaks where the timer's PATH does not reach: PATH first, then ~/.local/bin; None when absent."""
    p = shutil.which("gitleaks")
    if p: return p
    c = pathlib.Path.home() / ".local/bin/gitleaks"
    return str(c) if c.is_file() and os.access(c, os.X_OK) else None



def run(*a, **k):
    return subprocess.run(a, capture_output=True, text=True, **k)


SCAN_VERSION = 2   # bump when what must be scanned changes; a prior partial scan is never enough then


def scan_key():
    """What invalidates old scan coverage: scanner version and binary, plus the human-judged ignore list."""
    try: ignore = hashlib.sha256((HERE / "mirror.ignore").read_bytes()).hexdigest()
    except OSError: ignore = "missing"
    try:
        g = gitleaks_bin(); st = os.stat(g) if g else None
        tool = f"{st.st_mtime_ns}:{st.st_size}" if st else "missing"
    except (OSError, TypeError): tool = "missing"
    return f"v{SCAN_VERSION}:{ignore}:{tool}"


def scan_state_read(root):
    try:
        st = json.loads((pathlib.Path(root) / "mirror_scan.json").read_text())
    except (OSError, ValueError):
        return {"repos": {}}
    return st if isinstance(st, dict) and isinstance(st.get("repos"), dict) else {"repos": {}}


def scan_state_write(root, state):
    """Atomically keep scan coverage; it names commits, files and rules, never secret values."""
    p = pathlib.Path(root) / "mirror_scan.json"
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, sort_keys=True) + "\n")
    os.replace(tmp, p)


def scan_refs(bare, entry):
    """Mark the commits an earlier scan already covered inside this pinned bare repo."""
    if not isinstance(entry, dict) or entry.get("key") != scan_key(): return
    raw_refs = entry.get("refs")
    refs = raw_refs if isinstance(raw_refs, dict) else {}
    shas = [x for x in dict.fromkeys([entry.get("head") or "", *refs.values()]) if re_full_sha(x)]
    if not shas: return
    ask = "".join(sha + "^{commit}\n" for sha in shas)
    r = run("git", "-C", str(bare), "cat-file", "--batch-check", input=ask)
    have = [sha for sha, line in zip(shas, r.stdout.splitlines()) if len(line.split()) >= 2 and line.split()[1] == "commit"]
    updates = "".join(f"update refs/scanned/{n} {sha}\n" for n, sha in enumerate(have))
    if updates: run("git", "-C", str(bare), "update-ref", "--stdin", input=updates)


def re_full_sha(x):
    return isinstance(x, str) and len(x) == 40 and all(c in "0123456789abcdef" for c in x.lower())


def commit_reachable(bare, commit):
    """commit is reachable from a pinned branch or pinned HEAD; anything unauditable counts as reachable."""
    if not re_full_sha(commit): return True
    r = run("git", "-C", str(bare), "branch", "--format=%(refname)", "--contains", commit)
    if r.returncode == 0 and r.stdout.strip(): return True
    return run("git", "-C", str(bare), "merge-base", "--is-ancestor", commit, "refs/mirror/head").returncode == 0


def _kept_finding(x):
    """One redacted finding's identifying cells; Match and Secret never enter mirror_scan.json."""
    if not isinstance(x, dict): return {}
    return {k: x.get(k) or "" for k in ("Fingerprint", "Commit", "File", "RuleID", "StartLine")}


def leaks_detail(*args):
    """(stderr summary, redacted findings, scan completed) for one gitleaks run."""
    g = gitleaks_bin()
    if g is None: raise SystemExit("gitleaks not found: refusing to scan")
    fd, report = tempfile.mkstemp(prefix="gitleaks-", suffix=".json")
    os.close(fd); pathlib.Path(report).unlink(missing_ok=True)
    try:
        r = run(g, "detect", "--redact", "--no-banner", "-i", str(HERE / "mirror.ignore"), "--report-format", "json", "--report-path", report, *args)
        try: found = json.loads(pathlib.Path(report).read_text())
        except (OSError, ValueError): found = []
    finally:
        pathlib.Path(report).unlink(missing_ok=True)
    found = [_kept_finding(x) for x in found if isinstance(x, dict)] if isinstance(found, list) else []
    err = "" if r.returncode == 0 else (r.stderr.strip().splitlines() or ["gitleaks failed"])[-1]
    leaks_rc = r.returncode == 1 and bool(found)
    return err, found, r.returncode == 0 or leaks_rc


def leaks(*args):
    return leaks_detail(*args)[0]


def pin(kind, rel, at, clean=None, prior_scan=None):
    """(why the entry may not be sent else '', what was pinned at `at`). The pinned copy is what gets scanned and what gets
    sent, so a commit or edit landing meanwhile stays here until the next run. A repo scan covers only commits the previous
    scan state did not cover; findings in still-reachable old commits stay refusals until they leave every branch."""
    p = HOME / rel
    if p.is_symlink() or not (p.is_dir() if kind == "repo" else p.is_file()): return "not there, or a link", None
    if kind == "file":
        if sandbox_ssh.denied(p): return "on the box deny list", None
        shutil.copy2(p, at)
        text = at.read_text(errors="replace")
        why = "scrub changes it" if scrub(text) != text else leaks("--no-git", "-s", str(at))
        return why, hashlib.sha256(at.read_bytes()).hexdigest()
    if not sandbox_ssh.allowed(p): return "on the box deny list (or not a git repo)", None
    run("git", "init", "-q", "--bare", str(at), check=True)
    r = run("git", "-C", str(at), "fetch", "-q", "--no-tags", str(p), "+refs/heads/*:refs/heads/*", "+HEAD:refs/mirror/head")
    if r.returncode: return "could not copy its branches", None
    scan_refs(at, prior_scan)
    g = lambda *a: run("git", "-C", str(at), *a).stdout.strip()
    refs = dict(l.split(" ", 1)[::-1] for l in g("for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads").splitlines())
    head, branch = g("rev-parse", "refs/mirror/head"), run("git", "-C", str(p), "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    info = {"head": head, "branch": branch if refs.get(branch) == head else "", "refs": refs}
    # merges show no diff by default: remerge shows what a merge itself added (a secret typed into a conflict resolution)
    if clean is not None and prior_scan is None:
        # commits behind a tip that already passed were scanned then. A tip git no longer has is left out: gitleaks exits 0 when
        # git fails, so an unknown revision here would pass without scanning anything.
        seen = [t for t in clean.get(rel, []) if run("git", "-C", str(at), "cat-file", "-e", t + "^{commit}").returncode == 0]
        skip = " --not " + " ".join(seen) if seen else ""
        why = leaks("-s", str(at), "--log-opts=--diff-merges=remerge --branches refs/mirror/head" + skip)
        # remerge shows nothing for an octopus, so those are diffed against every parent instead
        if not why and g("rev-list", "--min-parents=3", "--branches", "refs/mirror/head", *skip.split()):
            why = leaks("-s", str(at), "--log-opts=--min-parents=3 --diff-merges=separate --branches refs/mirror/head" + skip)
        if not why: clean[rel] = sorted({head, *refs.values()})
    else:
        revs = "--all --not --glob=refs/scanned"
        def detail(args):
            return leaks_detail(*args)
        why, found, complete = detail(("-s", str(at), f"--log-opts=--diff-merges=remerge {revs}"))
        # remerge shows nothing for an octopus, so those are diffed against every parent instead
        if g("rev-list", "--min-parents=3", "--all", "--not", "--glob=refs/scanned"):
            why2, found2, complete2 = detail(("-s", str(at), f"--log-opts=--min-parents=3 --diff-merges=separate {revs}"))
            why = why or why2
            complete = complete and complete2
            found += found2
        if isinstance(prior_scan, dict) and prior_scan.get("key") == scan_key():
            for x in prior_scan.get("leaks") or []:
                commit = isinstance(x, dict) and x.get("Commit") or ""
                if not commit or commit_reachable(at, str(commit)):
                    found.append(x)   # still reachable in the pinned refs (or unauditable): the refusal stands
        dedup = {(x.get("Fingerprint") or f"{x.get('Commit')}:{x.get('File')}:{x.get('RuleID')}:{x.get('StartLine')}"): x for x in found if isinstance(x, dict)}
        found = list(dedup.values())
        if found and not why: why = f"leaks found: {len(found)}"
        if complete:
            info["scan"] = {"key": scan_key(), "head": head, "refs": refs, "leaks": found}
    return why, info


def admin(script, **k):
    r = subprocess.run([*sandbox_ssh._ssh_base(), "bash -s"], input="set -eu; umask 022\n" + script, capture_output=True, text=True, **k)
    if r.returncode: raise SystemExit(f"box: {r.stderr.strip()[-400:]}")
    return r.stdout


# Runs on the box: whatever is under root and not a listed, passing entry goes, whether or not an earlier run finished.
PRUNE = """import os, shutil
keep = set({keep})
def walk(d, pre):
    for e in list(os.scandir(d)):
        rel = pre + e.name
        if rel in keep and not e.is_symlink(): continue
        if e.is_dir(follow_symlinks=False):
            if any(k.startswith(rel + "/") for k in keep): walk(e.path, rel + "/")
            else: shutil.rmtree(e.path)
        else: os.unlink(e.path)
walk({root}, "")
"""


def prune_script(root, keep):
    return PRUNE.format(keep=repr(sorted(keep)), root=repr(root))


def send(kind, rel, pinned, info):
    dst = f"{mirror.root()}/root/{rel}"; q = shlex.quote(dst)
    ssh = shlex.join(["ssh", *sandbox_ssh._opts(), "-o", "LogLevel=ERROR", "-p", str(sandbox_ssh.cfg("port"))])
    url = f"{sandbox_ssh._target()}:{dst}"
    if kind == "file":
        admin(f"mkdir -p {shlex.quote(str(pathlib.PurePosixPath(dst).parent))}")
        r = run("rsync", "-t", "--chmod=F644", "-e", ssh, str(pinned), url)
    else:
        admin(f"mkdir -p {q}; cd {q}; [ -d .git ] || git init -q; git config receive.denyCurrentBranch ignore; git checkout -q --detach 2>/dev/null || true\n"
              f"git config --system --get-all safe.directory | grep -qxF {q} || sudo -n git config --system --add safe.directory {q}")
        r = run("git", "-C", str(pinned), "push", "-q", "-f", "--prune", "--no-verify", url, "+refs/heads/*:refs/heads/*",
                "+refs/mirror/head:refs/mirror/head", env={**os.environ, "GIT_SSH_COMMAND": ssh})
    if r.returncode: raise SystemExit(f"send {rel}: {r.stderr.strip()[-400:]}")
    if kind == "repo":
        on = f"git symbolic-ref HEAD refs/heads/{shlex.quote(info['branch'])} && git reset -q --hard" if info["branch"] else f"git checkout -qf --detach {info['head']}"
        # objects of a removed or rewritten branch would otherwise stay readable
        admin(f"cd {q}; {on}; git clean -qfdx; rm -f .git/ORIG_HEAD .git/FETCH_HEAD; git reflog expire --expire=now --all; git gc -q --prune=now")


def _sync_lock(root):
    """The one lock every sync takes inside main, so manual runs share it with the tick's and two never overlap."""
    p = pathlib.Path(root) / "mirror_sync.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
    except OSError:
        fh.close(); raise SystemExit("mirror sync lock unavailable")
    return fh


def main(check=False, from_tick=False, state_root=None):
    root = pathlib.Path(state_root or STATE_ROOT); state = root / "mirror_sync.json"   # on this host, never the box's ROOT
    if gitleaks_bin() is None: raise SystemExit("gitleaks not found: nothing sent (fail closed)")
    ROOT, list_file = mirror.root(), settings.path("sandbox.ssh.mirror_list")
    if not ROOT or not list_file: raise SystemExit("set sandbox.ssh.mirror and sandbox.ssh.mirror_list first")
    listed = entries(list_file.read_text())
    fh = _sync_lock(root)
    try:
        sig = sync_signature(list_file, HOME)
        if from_tick and sync_recent(state):   # a hand run (say, to withdraw an entry) always sends
            print("mirror sync skipped: a successful send is less than 30 min old"); return 0
        if from_tick and not sync_needed(state, sig): return 0
        with tempfile.TemporaryDirectory() as tmp:
            good, bad, m = [], {}, {"repos": {}, "files": {}}
            scans = scan_state_read(root)
            for i, (kind, rel) in enumerate(listed):
                at = pathlib.Path(tmp) / str(i)
                why, info = pin(kind, rel, at, None, scans["repos"].get(rel))
                if isinstance(info, dict) and info.get("scan"):
                    scans["repos"][rel] = info.pop("scan")   # scan coverage is host state, not part of the box manifest
                    scan_state_write(root, scans)
                if why: bad[rel] = why; print(f"refused {rel}: {why}", file=sys.stderr); continue
                good.append((kind, rel, at)); m[f"{kind}s"][rel] = info
            if check:
                print("would send:", ", ".join(r for _, r, _ in good)); return 1 if bad else 0
            state.unlink(missing_ok=True)   # a run that fails from here is retried
            admin(f"rm -f {shlex.quote(f'{ROOT}/MANIFEST.json')}")   # nothing counts as mirrored while it changes
            admin(f"mkdir -p {shlex.quote(f'{ROOT}/root')}\npython3 - <<'PRUNE_EOF'\n{prune_script(f'{ROOT}/root', [r for _, r, _ in good])}PRUNE_EOF")
            for kind, rel, at in good:
                send(kind, rel, at, m["repos"].get(rel)); print("sent", rel)
        links = "".join(r + "\n" for _, r, _ in good)
        for name, body in (("LINKS", links), ("MANIFEST.json", json.dumps(m))):
            path, tmp = f"{ROOT}/{name}", f"{ROOT}/{name}.tmp"
            data = base64.b64encode((body.rstrip() + "\n").encode()).decode()
            admin(f"printf %s {shlex.quote(data)} | base64 -d > {shlex.quote(tmp)} && mv {shlex.quote(tmp)} {shlex.quote(path)}")
        if bad and good: sync_record(state, sig); return REFUSED_SENT
        if bad: return 1   # nothing went: retry rather than record
        sync_record(state, sig); return 0
    finally:
        try: fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError: pass
        fh.close()


def cli(argv):
    """main, plus a marker the next tick prints: a detached run's failure is otherwise only in its unit's journal."""
    root = pathlib.Path(argv[argv.index("--state-root") + 1] if "--state-root" in argv else STATE_ROOT)
    failed, why, rc = root / "mirror_sync.failed", "", 1
    try: rc = main("--check" in argv, "--from-tick" in argv, root)
    except (Exception, SystemExit) as e: why = f"{type(e).__name__}: {e}"; raise
    finally:
        if "--check" not in argv:
            if rc == 1: failed.write_text(" ".join((why or "nothing was sent; see the unit's journal").split())[:300] + "\n")
            else: failed.unlink(missing_ok=True)
    return rc


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
