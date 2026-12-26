"""Scrub box errors, check returned archives and restore named home outputs."""
import io, os, pathlib, tarfile, tempfile
from swarm.core import secrets as _secrets


def scrub_box_error(task, err, scrub):
    """A box error for a note or STATUS row: keys and the task's env secret values are removed first."""
    values = _secrets.env_secret_values((task.get("opts") or {}).get("env"))
    try: return _secrets.scrub(scrub(str(err)), values=values)
    except Exception: return "box error"


def _tar_has_secret(data, keys):
    """True when any file name or decompressed file in the collected tar.gz carries a key."""
    if not data or not keys: return False
    raw = [k.encode() for k in keys]; overlap = max(len(k) for k in raw) - 1
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            for m in tf:
                if any(k in m.name for k in keys): return True
                f = tf.extractfile(m) if m.isfile() else None
                if not f: continue
                tail = b""
                while chunk := f.read(1 << 20):
                    buf = tail + chunk
                    if any(k in buf for k in raw): return True
                    tail = buf[-overlap:] if overlap > 0 else b""
    except Exception:
        return False
    return False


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
