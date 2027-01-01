"""Read-only inspection for tidy's temporary directory sweep."""
import os
import stat
import subprocess
import time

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


def _entries(root):
    """os.scandir entries split the way os.walk presents them: directory symlinks are dirs, but are not descended into."""
    with os.scandir(root) as it:
        found = list(it)
    dirs, files, entries = [], [], []
    for entry in found:
        try: is_dir = entry.is_dir()
        except OSError: is_dir = False
        entries.append((entry, is_dir))
        (dirs if is_dir else files).append(entry.name)
    return dirs, files, entries


def inspect_entry(path, info, kind, cut):
    """Return a keep reason or an optional removal label and measured size. kind: own, listed, or unsigned (Python's default temp name)."""
    directory = stat.S_ISDIR(info.st_mode)
    unsigned = kind == "unsigned"
    if unsigned and not (directory and stat.S_IMODE(info.st_mode) == 0o700):
        return "tmp no writer signature", None, 0
    newest, size = None, 0
    label = None
    if directory:
        recent, result, result_size = False, None, 0

        def scan(root):
            """Scan in os.walk's top-down order. Once a non-unsigned tree is known recent, only repo guards still matter."""
            nonlocal newest, size, label, recent, result, result_size
            future = time.time() + 86400   # a test fixture's far-future mtime is not use
            dirs, files, entries = _entries(root)
            if root == path and not dirs and not files:
                label = "tmp empty"
                return True
            if kind != "own" and (guard := _repo_guard(root, dirs, files)):
                result = guard
                return True
            for entry, is_dir in [x for x in entries if x[1]] + [x for x in entries if not x[1]]:
                item = entry.stat(follow_symlinks=False)
                used = item.st_mtime if item.st_mtime <= future else 0.0
                newest = used if newest is None else max(newest, used)
                if not stat.S_ISDIR(item.st_mode): size += item.st_size
                if unsigned and size > MAX_BYTES:
                    result, result_size = "tmp over 50 MB", size
                    return True
                if used >= cut:
                    if kind == "own":
                        result = "tmp recent"
                        return True
                    recent = True
            if unsigned:
                label = "tmp mkdtemp"
            for entry, is_dir in entries:
                if is_dir and not entry.is_symlink() and scan(entry.path): return True
            return False

        scan(path)
        if result: return result, None, result_size
    if label == "tmp mkdtemp": cut -= 2 * 86400
    if (info.st_mtime if newest is None else newest) >= cut:
        return "tmp recent", None, 0
    return None, label, size if directory else info.st_size
