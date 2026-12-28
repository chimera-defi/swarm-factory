"""Shared per-project box inputs: resolve and check them, snapshot once per box group, restore pristine before each member."""
from __future__ import annotations

import hashlib, io, os, pathlib, subprocess, tarfile

TMP = "/tmp"


def _project_top(tree_path):
    """The project checkout a worktree belongs to: the repo root, not the linked worktree itself."""
    out = subprocess.run(["git", "-C", str(tree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True).stdout.strip() or ""
    p = pathlib.Path(out).resolve() if out else pathlib.Path(tree_path).resolve()
    if p.name == ".git": return str(p.parent)
    if p.name == "worktrees" and p.parent.name == ".git": return str(p.parent.parent)
    return str(p)


def project_shared_inputs(top):
    """Configured shared file and directory inputs for this project (routing repos.shared_inputs), else []."""
    from swarm.core import pools as _pools
    repos = (_pools.R or {}).get("repos") or {}
    bag = repos.get("shared_inputs") or {}
    if isinstance(bag, dict):
        t = str(top)
        raw = bag.get(t) or bag.get(os.path.realpath(t)) or []
    else:
        raw = bag
    return [str(x) for x in (raw or [])]


def check_shared_inputs(raws, public_only=False):
    """Resolve every input recursively; refuse links, secrets, private inputs on a public lane and denied paths."""
    from swarm.boxes import pins as _pins
    from swarm.core import privacy as _privacy
    files = []
    for raw in raws:
        p = pathlib.Path(os.path.expanduser(str(raw)))
        if p.is_symlink(): raise RuntimeError(f"shared input refused: {raw} is a link")
        if not p.exists(): raise RuntimeError(f"shared input refused: {raw} is missing")
        p = p.resolve()
        if p.is_dir():
            for root, dirs, names in os.walk(p):
                for d in list(dirs):
                    if (pathlib.Path(root) / d).is_symlink(): raise RuntimeError(f"shared input refused: escaping link {pathlib.Path(root) / d}")
                for f in names:
                    fp = pathlib.Path(root) / f
                    if fp.is_symlink(): raise RuntimeError(f"shared input refused: escaping link {fp}")
                    files.append(fp)
        elif p.is_file():
            files.append(p)
        else:
            raise RuntimeError(f"shared input refused: {raw} is neither file nor directory")
    home = pathlib.Path.home().resolve()
    out = []
    for f in files:
        try:
            if f.is_relative_to(home):
                if not _pins.box_ships_file(f, f) or _pins.box_denied(f): raise RuntimeError(f"shared input refused: {f} is not shippable")
            else:
                if not _pins.box_ships_file(f): raise RuntimeError(f"shared input refused: {f} is not shippable")
                if _pins.box_denied(f): raise RuntimeError(f"shared input refused: {f} is denied on the box")
        except AttributeError:
            raise RuntimeError("shared input refused: pins are not wired")
        if public_only:
            try:
                text = f.read_text(encoding="utf-8", errors="replace") if f.stat().st_size <= 500_000 else ""
            except OSError:
                text = ""
            if _privacy.privacy_scan(text): raise RuntimeError(f"shared input refused: {f} holds private content on a public lane")
            priv = _privacy.private_repo_paths()
            if priv and any(os.path.realpath(str(f)).startswith(os.path.realpath(str(q)) + os.sep) or os.path.realpath(str(q)) == os.path.realpath(str(f)) for q in priv):
                raise RuntimeError(f"shared input refused: {f} sits in a private repo on a public lane")
        out.append(f)
    return out


def _shared_snapshot(files):
    """One deduplicated tar.gz of every shared input, member paths absolute minus the leading slash."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=1) as tf:
        for f in files:
            tf.add(str(f), arcname=str(f).lstrip("/"), recursive=False)
    return buf.getvalue()


def _restore_shared_cmd(key):
    bx = f"{TMP}/swarm-shared/{key}"
    return f"rm -rf {bx} && mkdir -p {bx} && tar xf {TMP}/shared-{key}.tgz -C {bx} && echo '<<<ok>>>'"


def stage_shared_inputs(b, did, top, public_only=False):
    """Upload one deduplicated snapshot of the project's shared inputs; (key, root) or None when unconfigured."""
    raws = project_shared_inputs(top)
    if not raws: return None
    if not callable(getattr(b, "put", None)) or not callable(getattr(b, "drs", None)):
        raise RuntimeError("shared inputs are configured but this backend cannot upload or run them")
    files = check_shared_inputs(raws, public_only)
    key = hashlib.sha1(str(top).encode()).hexdigest()[:12]
    data = _shared_snapshot(files)
    if not b.put(did, f"{TMP}/shared-{key}.tgz", data): raise RuntimeError("shared input snapshot upload failed")
    rc, said = b.drs(did, _restore_shared_cmd(key), 120)
    if (said or "").strip() != "ok": raise RuntimeError(f"shared input snapshot did not reach the box: {(said or '')[:120]}")
    return key, f"{TMP}/swarm-shared/{key}"
