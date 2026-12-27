"""Scrub box errors, check returned archives and patches, apply them, and restore named home outputs."""
import io, os, pathlib, subprocess, tarfile, tempfile
from swarm.core import secrets as _secrets


def scrub_box_error(task, err, scrub):
    """A box error for a note or STATUS row: keys and the task's env secret values are removed first."""
    values = _secrets.env_secret_values((task.get("opts") or {}).get("env"))
    try: return _secrets.scrub(scrub(str(err)), values=values)
    except Exception: return "box error"


def _tar_has_secret(data, keys):
    """True when any file name, link target or decompressed file in the collected tar.gz carries a key, or when the archive cannot be read to its end."""
    if not data or not keys: return False
    raw = [k.encode() for k in keys]; overlap = max(len(k) for k in raw) - 1
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            for m in tf:
                if any(k in m.name or k in m.linkname for k in keys): return True
                f = tf.extractfile(m) if m.isfile() else None
                if not f: continue
                tail = b""
                while chunk := f.read(1 << 20):
                    buf = tail + chunk
                    if any(k in buf for k in raw): return True
                    tail = buf[-overlap:] if overlap > 0 else b""
    except Exception:
        return True   # what cannot be checked is refused
    return False


class KeyInResult(RuntimeError): """A box result that carries a secret: nothing of it is kept."""
MAX_FILES_BYTES = 4 << 30   # unpacked size of one job's collected files


def extract_files(data, dest):
    """Unpack a job's collected files: plain files and directories only, inside dest. Links, devices and paths that leave dest are dropped."""
    dest = pathlib.Path(dest); total = 0
    def safe(m, path):
        nonlocal total
        if not (m.isfile() or m.isdir()): return None
        total += m.size
        if total > MAX_FILES_BYTES: raise RuntimeError("collected files are too large")
        try: return tarfile.data_filter(m, path)
        except tarfile.FilterError: return None
    dest.mkdir(exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf: tf.extractall(dest, filter=safe)


def _changed_file_has(path, keys):
    """True when a file changed or added in this worktree holds a key: a binary patch hides it until it is applied."""
    raw = [k.encode() for k in keys]; names = b""
    for args in (["diff", "--name-only", "-z", "HEAD"], ["ls-files", "--others", "--exclude-standard", "-z"]):
        names += subprocess.run(["git", "-C", path, *args], capture_output=True, check=True).stdout
    for n in filter(None, names.split(b"\0")):
        p = os.path.join(os.fsencode(path), n)
        if os.path.islink(p): data = os.readlink(p)
        elif os.path.isfile(p): data = pathlib.Path(os.fsdecode(p)).read_bytes()
        else: continue
        if any(k in data for k in raw): return True
    return False


def apply_patch(path, patch, keys, reset, note=lambda flags, err: None):
    """Apply a box patch to a job's worktree. Returns "" or why not; KeyInResult when it puts one of keys in a file. Unless it applied, the worktree is back at its last commit: no conflict marker, .rej file or key is left to commit."""
    err = "patch did not apply"
    try:
        for flags in (["--binary", "--index"], ["--binary", "--3way"], ["--binary", "--reject"]):
            r = subprocess.run(["git", "-C", path, "apply", *flags, "-"], input=patch, capture_output=True)
            if r.returncode == 0:
                if not (keys and _changed_file_has(path, keys)): return ""
                raise KeyInResult("key in box result")
            err = r.stderr.decode(errors="replace")[:300] or err; note(" ".join(flags), err)
    except Exception:
        reset(path, "HEAD"); raise
    reset(path, "HEAD")
    return err


def land_writes(lane, task, files, writes, write_ok, note):
    """Bring back the new home files a box job wrote (named in writes: path -> home-relative), after the key check: refuse one that now exists on this host or sits where pins.write_ok forbids."""
    home = pathlib.Path.home().resolve(); members = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(files), mode="r:*") as tf:
            for m in tf:
                if m.isfile(): members[os.path.normpath(m.name)] = tf.extractfile(m).read()
    except Exception: return
    for hp, rel in writes.items():
        data = members.get(os.path.normpath(rel))
        if data is None: continue
        p = pathlib.Path(hp)
        if p.resolve() != p or p.exists() or not write_ok(p, home, None, False): note(lane, task["id"], "box output refused", f"{hp} changed or is not writable from the box"); continue
        p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=p.parent) as tmp:
            tmp.write(data)
            tmp.flush()
            try: os.link(tmp.name, p)
            except FileExistsError: note(lane, task["id"], "box output refused", f"{hp} already exists")
