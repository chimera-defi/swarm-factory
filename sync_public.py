#!/usr/bin/env python3
"""Sync main to the public mirror as one snapshot commit after the full export and test suite pass."""
import datetime as dt
import fcntl
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import swarm_paths  # noqa: F401  (puts src/swarm on sys.path)
from swarm.core import paths as _paths

HERE = pathlib.Path(__file__).resolve().parent


class MirrorError(Exception):
    pass


def git(cwd, *args, env=None):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)


def _tail(text, limit=300):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:limit]


def _err(r):
    return _tail(r.stderr) or _tail(r.stdout) or f"exit {r.returncode}"


def _repo(state):
    if remote := os.environ.get("SWARM_MIRROR_REPO"):
        return pathlib.Path(remote).resolve()
    return state if (state / ".git").exists() else HERE


def _record(state, last, sha, public_sha, synced_at, error):
    _paths.json_save(state / "mirror.json", {
        "main_sha": sha or last.get("main_sha") or "",
        "public_sha": public_sha if public_sha is not None else (last.get("public_sha") or ""),
        "synced_at": synced_at if synced_at is not None else (last.get("synced_at") or ""),
        "error": error,
    })


def _alert(error, previous):
    if error == previous:
        return
    to = os.environ.get("SWARM_MIRROR_ALERT")
    if not to:
        return
    try:
        import land_ready
        key = "public-mirror-" + hashlib.sha256(error.encode()).hexdigest()[:16]
        land_ready.post_bus("public mirror sync failed: " + error, key, to=to, sender="swarm-mirror")
    except Exception:
        pass


def _clone(clone, remote):
    if not remote:
        raise MirrorError("remote: SWARM_MIRROR_REMOTE is not set")
    clone.parent.mkdir(parents=True, exist_ok=True)
    if not (clone / ".git").exists():
        if clone.exists():
            shutil.rmtree(clone)
        r = subprocess.run(["git", "clone", "-q", remote, str(clone)], capture_output=True, text=True)
        if r.returncode:
            raise MirrorError("clone: " + _err(r))
    else:
        r = git(clone, "fetch", "-q", "--prune", "origin")
        if r.returncode:
            raise MirrorError("fetch: " + _err(r))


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
        raise MirrorError("guard: public HEAD has content main never had: " + ", ".join(sorted(bad)[:8]))


def _author(clone, repo, main_sha, head):
    r = git(clone, "log", "-1", "--format=%an%n%ae", head) if head else None
    lines = [line for line in (r.stdout.splitlines() if r and r.returncode == 0 else []) if line.strip()]
    if len(lines) < 2:
        r = git(repo, "log", "-1", "--format=%an%n%ae", main_sha)
        lines = [line for line in (r.stdout.splitlines() if r.returncode == 0 else []) if line.strip()]
    name = lines[0] if lines else "swarm-mirror"
    email = lines[1] if len(lines) > 1 else "swarm-mirror@local"
    return name, email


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


def _tests(state, clone):
    env = {**os.environ, "SWARM_ROUTING": str(clone / "examples" / "routing.example.json")}
    cmd = os.environ.get("SWARM_MIRROR_TEST")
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
            raise MirrorError("tests: FAILED " + ", ".join(names[:8]) + (" (+%d more)" % (len(names) - 8) if len(names) > 8 else ""))
        raise MirrorError("tests: " + _err(r))


def _push(clone, branch):
    r = git(clone, "push", "-q", "origin", branch)
    if r.returncode:
        raise MirrorError("push: " + _err(r))


_LOCAL_RETRY = ("export:", "guard:", "tests:")


def _waits_for_main(error):
    return isinstance(error, str) and error.startswith(_LOCAL_RETRY)


def _run(state):
    last = _paths.json_load(state / "mirror.json", {})
    if not isinstance(last, dict):
        last = {}
    sha = ""
    try:
        repo = _repo(state)
        r = git(repo, "rev-parse", "main")
        if r.returncode:
            raise MirrorError("main sha: " + _err(r))
        sha = r.stdout.strip()
        if not last.get("error") and last.get("main_sha") == sha:
            return 0
        if last.get("error") and last.get("main_sha") == sha and _waits_for_main(last["error"]):
            return 0
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "o"
            env = {**os.environ, "SWARM_EXPORT_REF": sha, "SWARM_EXPORT_REPO": str(repo)}
            r = subprocess.run(["bash", str(repo / "export.sh"), str(out)], cwd=repo, env=env,
                               capture_output=True, text=True)
            if r.returncode:
                raise MirrorError("export: " + _err(r))
            clone = state / "mirror" / "public"
            _clone(clone, os.environ.get("SWARM_MIRROR_REMOTE"))
            branch, head = _prepare(clone)
            _guard(repo, clone, sha, last)
            author = _author(clone, repo, sha, head)
            public_sha = _snapshot(clone, out, author, sha)
            _tests(state, clone)
            _push(clone, branch)
        _record(state, last, sha, public_sha,
                dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "")
        return 0
    except Exception as e:
        error = str(e).strip() or type(e).__name__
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
