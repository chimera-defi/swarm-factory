#!/usr/bin/env python3
"""Sync main to the public copy as one snapshot commit, after the export check, a second check of what is new, and the test suite.
Where it goes is the export.* settings. A file named HOLD in <state>/mirror stops publishing; <state>/mirror/changes.md is what the last sync added."""
import logging
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

from swarm.addons import export_guard

from swarm.core import notify, paths as _paths, settings

HERE = _paths.CODE


class MirrorError(Exception):
    """The one-line reason that mirror.json keeps; detail is every line of it, for the terminal."""

    def __init__(self, reason, detail=""):
        super().__init__(reason)
        self.detail = detail.strip()


def git(cwd, *args, env=None):
    """Use the mirror environment and propagate launch errors."""
    from swarm.core.landing import state as landing_state
    return landing_state.git_proc(cwd, *args, text=True, env=env)


def _tail(text, limit=300):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:limit]


def _err(r):
    return _tail(r.stderr) or _tail(r.stdout) or f"exit {r.returncode}"


def _repo(state):
    if remote := os.environ.get("SWARM_MIRROR_REPO"):
        return pathlib.Path(remote).resolve()
    return state if (state / ".git").exists() else HERE


def _setting(env, key):
    return os.environ.get(env) or settings.get(key)


def _destination(remote):
    """What mirror.json keeps of the remote: enough to see that it changed, not the address, which may hold a token."""
    return hashlib.sha256(str(remote or "").encode()).hexdigest()[:16]


def _config_hash():
    """What a user edits to get past a failed sync, so that the edit is tried without waiting for main to move."""
    used = [settings.get(key) for key in sorted(settings.SETTINGS) if key.startswith("export.")]
    used += [os.environ.get(name) for name in ("SWARM_MIRROR_TEST", "SWARM_EXPORT_PRIVATE_NAMES")]
    return hashlib.sha256(json.dumps(used).encode()).hexdigest()[:16]


def _record(state, last, sha, public_sha, synced_at, error):
    _paths.json_save(state / "mirror.json", {
        "destination": last.get("destination") or "",
        "config": last.get("config") or "",
        "main_sha": sha or last.get("main_sha") or "",
        "public_sha": public_sha if public_sha is not None else (last.get("public_sha") or ""),
        "synced_at": synced_at if synced_at is not None else (last.get("synced_at") or ""),
        "error": error,
    })


def _alert(error, previous):
    if error == previous:
        return
    to = _setting("SWARM_MIRROR_ALERT", "export.alert")
    if not to:
        return
    try:
        key = "public-mirror-" + hashlib.sha256(error.encode()).hexdigest()[:16]
        notify.post_bus("public mirror sync failed: " + error, key, to=to, sender="swarm-mirror")
    except Exception as exc: logging.getLogger(__name__).debug("public mirror alert failed: %s", type(exc).__name__)


def _clone(clone, remote):
    clone.parent.mkdir(parents=True, exist_ok=True)
    if (clone / ".git").exists() and git(clone, "config", "remote.origin.url").stdout.strip() == remote:   # never push to a former destination
        r = git(clone, "fetch", "-q", "--prune", "origin")
        if r.returncode:
            raise MirrorError("fetch: " + _err(r))
        if git(clone, "for-each-ref", "refs/remotes").stdout.strip():
            return
        # nothing was ever published: any commit here is a snapshot that a run refused, and must not go out under the next one
    if clone.exists():
        shutil.rmtree(clone)
    r = subprocess.run(["git", "clone", "-q", remote, str(clone)], capture_output=True, text=True)
    if r.returncode:
        raise MirrorError("clone: " + _err(r))
    git(clone, "remote", "set-url", "origin", remote)   # as written, so the next run compares equal


def _prepare(clone):
    branch = "main"
    for cand in ("main", "master"):
        if git(clone, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{cand}").returncode == 0:
            branch = cand
            break
    else:
        if git(clone, "rev-parse", "--verify", "-q", "HEAD").returncode == 0:
            b = git(clone, "symbolic-ref", "--short", "HEAD").stdout.strip()
            if b:
                branch = b
    if git(clone, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}").returncode == 0:
        r = git(clone, "checkout", "-q", "-B", branch, f"origin/{branch}")
    elif git(clone, "rev-parse", "--verify", "-q", "HEAD").returncode == 0:
        r = git(clone, "checkout", "-q", "-B", branch)
    else:
        r = git(clone, "checkout", "-q", "--orphan", branch)
    if r.returncode:
        raise MirrorError("checkout: " + _err(r))
    git(clone, "reset", "-q", "--hard")
    head = git(clone, "rev-parse", "--verify", "-q", "HEAD").stdout.strip()
    return branch, head


def _guard(repo, clone, main_sha, last):
    head = git(clone, "rev-parse", "--verify", "-q", "HEAD").stdout.strip()
    if not head or head == last.get("public_sha"):
        return
    objs = git(repo, "rev-list", "--objects", main_sha)
    if objs.returncode:
        raise MirrorError("guard: " + _err(objs))
    known = {line.split(" ", 1)[0] for line in objs.stdout.splitlines() if line.strip()}
    tree = git(clone, "ls-tree", "-r", "-z", "HEAD")
    if tree.returncode:
        raise MirrorError("guard: " + _err(tree))
    gi_forms = set()
    r = git(repo, "rev-list", main_sha, "--", ".gitignore")
    if r.returncode == 0:
        for c in r.stdout.split():
            s = git(repo, "show", f"{c}:.gitignore")
            if s.returncode == 0:
                gi_forms.add("\n".join(line for line in s.stdout.splitlines() if line != "!/INTERNALS.md"))
    s = git(repo, "show", f"{main_sha}:.gitignore")
    if s.returncode == 0:
        gi_forms.add("\n".join(line for line in s.stdout.splitlines() if line != "!/INTERNALS.md"))
    bad = []
    for entry in tree.stdout.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3:
            continue
        sha = parts[2]
        if sha in known:
            continue
        if path == ".gitignore" and gi_forms:
            pub_gi = git(clone, "show", "HEAD:.gitignore")
            if pub_gi.returncode == 0 and "\n".join(pub_gi.stdout.splitlines()) in gi_forms:
                continue
        bad.append(path)
    if bad:
        reason = "guard: public HEAD has content main never had: "
        raise MirrorError(reason + ", ".join(sorted(bad)[:8]), "\n".join(reason + path for path in sorted(bad)))


def _author(clone, head):
    """The name and address on the public commits: those of the last one there. The first never takes them from the private repository."""
    if m := re.fullmatch(r"\s*([^<>]+?)\s*<([^<>\s]+)>\s*", settings.get("export.author")): return m.groups()
    r = git(clone, "log", "-1", "--format=%an%n%ae", head) if head else None
    lines = [line for line in (r.stdout.splitlines() if r and r.returncode == 0 else []) if line.strip()]
    return tuple(lines[:2]) if len(lines) > 1 else ("swarm-mirror", "swarm-mirror@localhost")


def _snapshot(clone, out, author, main_sha):
    for p in clone.iterdir():
        if p.name == ".git":
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    shutil.copytree(out, clone, symlinks=True, dirs_exist_ok=True)
    r = git(clone, "add", "-A")
    if r.returncode:
        raise MirrorError("commit: " + _err(r))
    env = {**os.environ,
           "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
           "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1]}
    r = git(clone, "commit", "-q", "--allow-empty", "-m", f"Sync from main {main_sha[:10]}", env=env)
    if r.returncode:
        raise MirrorError("commit: " + _err(r))
    return git(clone, "rev-parse", "HEAD").stdout.strip()


def _changes(clone, head, new):
    """{path: [added line]} of what this sync publishes that the public copy did not have; a deleted file has none."""
    base = head or git(clone, "hash-object", "-t", "tree", "/dev/null").stdout.strip()
    names = git(clone, "diff", "--no-renames", "--name-only", "-z", base, new)
    if names.returncode:
        raise MirrorError("diff: " + _err(names))
    added = {}
    for path in filter(None, names.stdout.split("\0")):
        r = subprocess.run(["git", "-C", str(clone), "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--text", "-U0", base, new, "--", path], capture_output=True)
        if r.returncode:
            raise MirrorError("diff: git failed for " + path)
        lines, hunk = [], False
        for line in r.stdout.decode("utf-8", "replace").split("\n"):
            hunk = hunk or line.startswith("@@")
            if hunk and line.startswith("+"): lines.append(line[1:])
        added[path] = lines
    return added


def _second_check(state, repo, sha, added):
    """Write the report of what is new and check it with the installed release's own rules: the commit may have changed the ones it came with."""
    report = state / "mirror" / "changes.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(f"# New in the public copy: main {sha[:10]}\n\n" + "".join(f"- {p}: {len(lines)} lines added\n" for p, lines in added.items())
                      + "".join(f"\n## {p}\n" + "".join(f"+{line}\n" for line in lines) for p, lines in added.items() if lines))
    try:
        scan = export_guard.scanner(export_guard.private_env(repo, sha), strict=True)
        bad = [f"{kind} in {scan.masked(p)}" for p, lines in added.items() for kind, _ in sorted(scan.lines("\n".join([p, *lines])))]
        with tempfile.TemporaryDirectory() as td:
            pathlib.Path(td, "added.txt").write_text("\n".join(line for lines in added.values() for line in lines))
            bad += export_guard.gitleaks(td)
    except export_guard.Refused as e:
        raise MirrorError(f"check: {e}") from None
    if bad:
        found = sorted(set(bad))
        raise MirrorError("check: " + ", ".join(found[:8]), "\n".join("check: " + f for f in found))
    if cmd := settings.get("export.review_cmd"):
        r = subprocess.run([str(report) if part == "{file}" else part for part in cmd], capture_output=True, text=True)
        if r.returncode:
            raise MirrorError("review: " + _err(r), r.stderr.strip() or r.stdout)


def _tests(state, clone):
    # without this installation's mirror and state: a test that syncs would otherwise push to the real mirror
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("SWARM_MIRROR_") and k != "SWARM_ROOT"},
           "SWARM_REQUIRE_EXPORT_GATE": "1", "SWARM_ROUTING": str(clone / "examples" / "routing.example.json")}
    cmd = _setting("SWARM_MIRROR_TEST", "export.test_cmd")
    if cmd:
        r = subprocess.run(cmd, shell=True, cwd=clone, env=env, capture_output=True, text=True)
    else:
        r = subprocess.run(["uv", "run", "--frozen", "python", "-m", "pytest", "tests", "-q", "-n", "2",
                            "-p", "no:cacheprovider"], cwd=clone, env=env, capture_output=True, text=True)
    if r.returncode:
        log = state / "mirror" / "tests.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("cmd: " + (cmd or "uv run --frozen python -m pytest tests -q -n 2")
                       + "\n\n--stdout--\n" + (r.stdout or "") + "\n--stderr--\n" + (r.stderr or ""))
        names = []
        for line in ((r.stdout or "") + "\n" + (r.stderr or "")).splitlines():
            parts = line.strip().split()
            if len(parts) > 1 and parts[0] in ("FAILED", "ERROR") and parts[1].startswith(("tests/", "test_")):
                if parts[1] not in names:
                    names.append(parts[1])
        if names:
            reason = "tests: FAILED " + ", ".join(names[:8]) + (" (+%d more)" % (len(names) - 8) if len(names) > 8 else "")
            raise MirrorError(reason, "\n".join(["tests: FAILED " + n for n in names] + [f"full output: {log}"]))
        raise MirrorError("tests: " + _err(r), f"tests: {_err(r)}\nfull output: {log}")


def _push(clone, branch):
    r = git(clone, "push", "-q", "origin", branch)
    if r.returncode:
        raise MirrorError("push: " + _err(r))


_LOCAL_RETRY = ("export:", "guard:", "check:", "review:", "tests:")


def _waits_for_main(error):
    return isinstance(error, str) and error.startswith(_LOCAL_RETRY)


def _run(state):
    if (state / "mirror" / "HOLD").exists():
        return 0
    last = _paths.json_load(state / "mirror.json", {})
    if not isinstance(last, dict):
        last = {}
    remote = _setting("SWARM_MIRROR_REMOTE", "export.remote")
    if not remote:
        print("export.remote is not set; nothing published")
        if last.get("error"):   # a failure from before: with nowhere to publish to, it would stand on every status line
            if last.get("public_sha"):
                _paths.json_save(state / "mirror.json", {**last, "error": "", "main_sha": ""})
            else:
                (state / "mirror.json").unlink(missing_ok=True)
        return 0
    if last.get("destination") not in (None, "", _destination(remote)): last = {}   # what was sent elsewhere says nothing about this one
    last["destination"] = _destination(remote)
    sha = ""
    try:
        repo = _repo(state)
        r = git(repo, "rev-parse", "main")
        if r.returncode:
            raise MirrorError("main sha: " + _err(r))
        sha = r.stdout.strip()
        config_hash, same_main = _config_hash(), last.get("main_sha") == sha
        if same_main and not last.get("error"):
            return 0
        if same_main and last.get("config") == config_hash and _waits_for_main(last["error"]):
            print("not retried: " + last["error"], file=sys.stderr)
            return 1
        last["config"] = config_hash
        if not shutil.which("gitleaks"):
            raise MirrorError("scanner: gitleaks not found: refusing")
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "o"
            env = {**os.environ, "SWARM_EXPORT_REF": sha, "SWARM_EXPORT_REPO": str(repo), "SWARM_EXPORT_STRICT": "1"}
            r = subprocess.run(["bash", str(repo / "scripts" / "export.sh"), str(out)], cwd=repo, env=env,
                               capture_output=True, text=True)
            if r.returncode:
                msg = _err(r)
                raise MirrorError(msg if msg.startswith("export:") else "export: " + msg, r.stderr)
            clone = state / "mirror" / "public"
            _clone(clone, remote)
            branch, head = _prepare(clone)
            _guard(repo, clone, sha, last)
            author = _author(clone, head)
            public_sha = _snapshot(clone, out, author, sha)
            _second_check(state, repo, sha, _changes(clone, head, public_sha))
            _tests(state, clone)
            _push(clone, branch)
        _record(state, last, sha, public_sha,
                dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "")
        return 0
    except Exception as e:
        error = str(e).strip() or type(e).__name__
        print(getattr(e, "detail", "") or error, file=sys.stderr)
        _record(state, last, sha, None, None, error)
        _alert(error, last.get("error") or "")
        return 1


def main():
    state = _paths.state_root(HERE)
    state.mkdir(parents=True, exist_ok=True)
    (state / "mirror").mkdir(parents=True, exist_ok=True)
    with open(state / "mirror" / "sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        return _run(state)


if __name__ == "__main__":
    raise SystemExit(main())
