"""Read-only inspection for tidy's temporary directory sweep."""
import os
import re
import stat
import subprocess

MAX_BYTES = 50 * 1024 * 1024


def open_paths():
    """Paths currently open or a process's cwd/exe; used to refuse removing an entry in use."""
    out = set()
    try: pids = os.listdir("/proc")
    except OSError: return out
    for pid in pids:
        if not pid.isdigit(): continue
        for sub in ("cwd", "exe"):
            try:
                t = os.readlink(f"/proc/{pid}/{sub}")
                if t.startswith("/"): out.add(t[:-10] if t.endswith(" (deleted)") else t)
            except OSError: pass
        try: fds = os.listdir(f"/proc/{pid}/fd")
        except OSError: continue
        for fd in fds:
            try:
                t = os.readlink(f"/proc/{pid}/fd/{fd}")
                if t.startswith("/"): out.add(t[:-10] if t.endswith(" (deleted)") else t)
            except OSError: pass
    return out


def _repo_guard(root, dirs, files):
    if ".git" in files or (".git" in dirs and os.path.islink(os.path.join(root, ".git"))):
        return "tmp linked worktree"
    # Check both ordinary and bare repositories. Treat unreadable config as unsafe.
    if os.path.basename(root) != ".git" and not ("HEAD" in files and "objects" in dirs):
        return
    config = os.path.join(root, "config")
    if "config" not in files or not stat.S_ISREG(os.lstat(config).st_mode):
        return "tmp unknown repo"
    result = subprocess.run(["git", "config", "--file", config, "--includes", "--name-only",
                             "--get-regexp", r"^remote\."], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 1 or "remotes" in dirs or "branches" in dirs and os.listdir(os.path.join(root, "branches")):
        return "tmp git remote"


def _fail(error):
    raise error


def inspect_entry(path, info, signed, cut):
    """Return a keep reason or an optional removal label and measured size."""
    directory = stat.S_ISDIR(info.st_mode)
    name = os.path.basename(path)
    private = directory and stat.S_IMODE(info.st_mode) == 0o700 and re.fullmatch(r"tmp[a-z0-9_]{8}", name)
    newest, size = None, 0
    label = None
    if directory:
        for root, dirs, files in os.walk(path, onerror=_fail):
            if root == path and not dirs and not files:
                label = "tmp empty"
                break
            if not signed and not private:
                return "tmp no writer signature", None, 0
            if private and (guard := _repo_guard(root, dirs, files)):
                return guard, None, 0
            for entry in dirs + files:
                item = os.lstat(os.path.join(root, entry))
                newest = item.st_mtime if newest is None else max(newest, item.st_mtime)
                if not stat.S_ISDIR(item.st_mode): size += item.st_size
                if private and size > MAX_BYTES:
                    return "tmp over 50 MB", None, size
            if not signed:
                label = "tmp mkdtemp"
    elif not signed:
        return "tmp no writer signature", None, 0
    if label == "tmp mkdtemp": cut -= 2 * 86400
    if (info.st_mtime if newest is None else newest) >= cut:
        return "tmp recent", None, 0
    return None, label, size if directory else info.st_size
