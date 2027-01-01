"""What swarm tidy clears outside the swarm folders: idle /tmp entries, session scratchpads and the second machine."""
import fnmatch
import os
import shutil
import stat
import subprocess
import time

# Shared homes and caches: their contents are not one job's scratch (scratchpads are walked one level down).
KEEP = ("claude-*", "tmux-*", "systemd-*", "node-compile-cache", ".*")
REGEN = {"node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".venv", "target"}
BOX_SCRIPT = os.path.join(os.path.dirname(__file__), "box_tidy.sh")


def targets(tmp):
    """Top-level tmp entries, then each entry of every session scratchpad."""
    for name in sorted(os.listdir(tmp)):
        if not any(fnmatch.fnmatchcase(name, g) for g in KEEP): yield os.path.join(tmp, name)
    pads = os.path.join(tmp, f"claude-{os.getuid()}", "s")
    try: sessions = sorted(os.listdir(pads))
    except OSError: return
    for session in sessions:
        pad = os.path.join(pads, session, "scratchpad")
        try: names = sorted(os.listdir(pad))
        except OSError: continue
        for name in names: yield os.path.join(pad, name)


def _git(path, *args):
    r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", path, *args], capture_output=True, text=True,
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return r.returncode, r.stdout.strip()


def _regenerable(line):
    """True for an ignored entry a build or test run makes again."""
    return line.startswith("!! ") and any(part in REGEN for part in line[3:].strip('"').split("/"))


def _landed(path, bare):
    """True when the repo at path holds nothing that exists only there."""
    if not bare:
        rc, out = _git(path, "status", "--porcelain", "--ignored")
        if rc or any(not _regenerable(line) for line in out.splitlines()) or _git(path, "stash", "list") != (0, ""):
            return False
    tips = set(_git(path, "for-each-ref", "--format=%(objectname)", "refs/heads", "refs/tags")[1].split())
    rc, head = _git(path, "rev-parse", "-q", "--verify", "HEAD")
    if not rc: tips.add(head)
    url = _git(path, "remote", "get-url", "origin")[1]
    if os.path.isabs(url) and os.path.isdir(url) and os.path.realpath(url) != os.path.realpath(path):
        for t in tips:
            rc, ref = _git(url, "for-each-ref", "--count=1", "--contains", t)
            if rc or not ref: return False
        return True
    return _git(path, "rev-list", "--count", "HEAD", "--branches", "--tags", "--not", "--remotes") == (0, "0")


def inspect(path, cut, now):
    """(keep reason or None, bytes). A future mtime (test fixtures write them) does not count as use."""
    info, size, stack = os.lstat(path), 0, [path]
    newest = info.st_mtime if info.st_mtime <= now + 86400 else 0.0
    if not stat.S_ISDIR(info.st_mode):
        if not stat.S_ISREG(info.st_mode): return "idle special file", 0
        return ("idle recent" if newest >= cut else None), info.st_size
    while stack:
        root = stack.pop()
        with os.scandir(root) as it: entries = list(it)
        names = {e.name: e for e in entries}
        if ".git" in names:
            dot = names[".git"].path
            if os.path.isfile(dot):
                with open(dot, errors="replace") as fh: link = fh.read(4096)
                if link.startswith("gitdir:") and os.path.exists(os.path.join(root, link[7:].strip())): return "idle worktree", 0
            elif os.path.exists(os.path.join(dot, "HEAD")) and not _landed(root, False): return "idle unlanded repo", 0
        elif "HEAD" in names and "objects" in names and os.path.basename(root) != ".git" and not _landed(root, True):
            return "idle unlanded repo", 0
        for e in entries:
            st = e.stat(follow_symlinks=False)
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)): return "idle special file", 0
            if cut <= st.st_mtime <= now + 86400: return "idle recent", 0
            if stat.S_ISDIR(st.st_mode): stack.append(e.path)
            else: size += st.st_size
    return ("idle recent" if newest >= cut else None), size


def sweep(run, ctx, opens, live, tmp):
    """Remove entries unused for tidy.idle_tmp_days that nothing holds and that hold no unlanded work; 0 is off."""
    days = float(ctx.conf.get("idle_tmp_days") or 0)
    if days <= 0 or not os.path.isdir(tmp) or os.path.islink(tmp): return
    env, held = ctx.env, set(opens) | set(live)
    texts = ctx.c.get("texts", [])
    for p in targets(tmp):
        try:
            info = os.lstat(p)
            if info.st_uid != os.getuid() or stat.S_ISLNK(info.st_mode): continue
            if any(o == p or o.startswith(p + os.sep) for o in held) or any(p.startswith(o + os.sep) for o in live if o != tmp):
                run.keep("idle open", p); continue
            if any(p in t for t in texts): run.keep("idle live brief", p); continue
            why, size = inspect(p, ctx.now - days * 86400, ctx.now)
        except OSError: run.keep("idle unreadable", p); continue
        if why: run.keep(why, p); continue
        if ctx.dry: run.gone(p, "idle scratch", size); continue
        try:
            if stat.S_ISDIR(info.st_mode): shutil.rmtree(p)
            else: os.unlink(p)
        except OSError: run.keep("idle remove failed", p, size); continue
        run.gone(p, "idle scratch", size); env.log_line("tidy", f"idle scratch: {p}")


def box(box_env, timeout=600):
    """Run box_tidy.sh on the machine box.env names; one summary line, "" when no box is set."""
    path = os.path.expanduser(box_env or "")
    if not path: return ""
    cmd = ["bash", "-c", '. "$1" && "${SSH[@]}" "$ADMIN@$BOX" bash -s < "$2"', "box-tidy", path, BOX_SCRIPT]
    try: r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e: return f"box: failed ({type(e).__name__})"
    lines = r.stdout.strip().splitlines()
    if r.returncode or not lines: return f"box: failed (exit {r.returncode}: {r.stderr.strip()[-200:]})"
    return lines[-1]
