"""Local container sandbox on Docker or rootless Podman (sandbox.docker).

Each job gets its own detached container from sandbox.docker.image, started with --rm,
a PID limit, a memory limit and a CPU limit. The container is force-removed when the
job's context ends, when a command times out and when a job is cancelled. Secrets in the
job environment reach the runtime only through a temporary 0600 --env-file that is
deleted immediately after the call, never on argv; no host folder is mounted.

Module functions follow the boxes/provider contract: available, open, drs, put, get.
"""
import contextlib
import os
import pathlib
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import threading
import time

from swarm.core import settings

NAME = "docker"
RUNTIMES = ("docker", "podman")
PRIVATE = True
OFFLOAD = True
ENV = True
SURVIVES_RESTART = False
PROBE_S = 30
PROBE = {"runtime": None, "at": 0.0, "ok": False}
LOCK = threading.Lock()


def cfg(key):
    """sandbox.docker.<key> from the routing config, or its default."""
    default = settings.SETTINGS[f"sandbox.docker.{key}"][0]
    value = settings.get(f"sandbox.docker.{key}")
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return default
    return default if value is None else value


def runtime():
    """The container runtime to use: docker or podman, or None when neither is installed."""
    want = str(cfg("runtime") or "auto").strip().lower()
    names = RUNTIMES if want == "auto" else (want,) if want in RUNTIMES else ()
    for name in names:
        if shutil.which(name):
            return name
    return None


detect_runtime = runtime


def _require_runtime():
    rt = runtime()
    if not rt:
        raise RuntimeError("container sandbox unavailable: neither docker nor podman is installed (or sandbox.docker.runtime names a missing one)")
    return rt


def available():
    """True when a runtime is installed and its daemon answers; cached briefly."""
    rt = runtime()
    if not rt:
        return False
    now = time.monotonic()
    if PROBE["runtime"] == rt and now - PROBE["at"] < PROBE_S:
        return PROBE["ok"]
    try:
        r = subprocess.run([rt, "info"], capture_output=True, timeout=8)
        ok = r.returncode == 0
    except Exception:
        ok = False
    PROBE.update(runtime=rt, at=now, ok=ok)
    return ok


class _Slots:
    """Cap on concurrent local containers from sandbox.docker.slots."""

    def __init__(self):
        self.cv, self.held = threading.Condition(), 0

    def free(self):
        return self.held < slots()

    def acquire(self):
        with self.cv:
            if self.held >= slots():
                return False
            self.held += 1
            return True

    def release(self):
        with self.cv:
            if self.held:
                self.held -= 1
            self.cv.notify_all()


SLOTS = _Slots()


def slots():
    """How many containers may run at once."""
    return int(cfg("slots"))


def slot_free():
    return SLOTS.free()


def take():
    return SLOTS.acquire()


def give():
    SLOTS.release()


def metadata():
    """Plain description of the provider for status output and tests."""
    return {
        "name": NAME,
        "backend": "container",
        "runtime": runtime(),
        "runtimes": list(RUNTIMES),
        "available": available(),
        "slots": slots(),
        "image": str(cfg("image")),
        "pids_limit": int(cfg("pids_limit")),
        "memory": str(cfg("memory")),
        "cpus": str(cfg("cpus")),
        "workspace": str(cfg("workspace")),
        "isolation": {"rm": True, "ephemeral": True, "pids_limit": int(cfg("pids_limit")),
                      "memory": str(cfg("memory")), "cpus": str(cfg("cpus")), "secret_env": "env-file"},
        "private": PRIVATE,
        "survives_restart": SURVIVES_RESTART,
    }


def _container_name(text):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", str(text or "job")).strip(".-") or "job"
    return ("swarm-" + safe)[:63].rstrip(".-")


def _env_file(env):
    """Write KEY=VALUE lines to a private 0600 temp file; returns its path or None. Raises on unsafe names/newlines."""
    if not env:
        return None
    bad = [str(k) for k in env if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))]
    if bad:
        raise RuntimeError(f"container sandbox cannot set env names: {', '.join(bad)[:100]}")
    for k, v in env.items():
        if "\n" in str(v) or "\r" in str(v) or "\0" in str(v):
            raise RuntimeError(f"container sandbox env {k} has a newline or NUL")
    fd, path = tempfile.mkstemp(prefix="swarm-docker-env-", suffix=".env")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for k, v in env.items():
                f.write(f"{k}={v}\n")
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _unlink(path):
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _force_rm(rt, name):
    """Remove the container and everything in it; never raises."""
    try:
        subprocess.run([rt, "rm", "-f", str(name)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError): pass
    return True


def delete(did):
    """Force-remove a container now, e.g. when its job is cancelled."""
    try:
        rt = _require_runtime()
    except RuntimeError:
        return False
    return _force_rm(rt, did)


def _marker_text(stdout, stderr=b""):
    out = stdout.decode(errors="replace") if isinstance(stdout, (bytes, bytearray)) else str(stdout or "")
    err = stderr.decode(errors="replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
    found = re.findall(r"<<<(.*?)>>>", out, re.S)
    return found[-1] if found else out + err


@contextlib.contextmanager
def open(job):
    """Start one isolated container for a job and force-remove it when the job ends, also on an error."""
    rt = _require_runtime()
    task = getattr(job, "task", None) or {}
    name = _container_name(f"{task.get('id') or 'job'}-{secrets.token_hex(4)}")
    env_path = _env_file(getattr(job, "env", None) or {})
    try:
        argv = [rt, "run", "-d", "--rm", "--name", name,
                "--pids-limit", str(int(cfg("pids_limit"))),
                "--memory", str(cfg("memory")),
                "--cpus", str(cfg("cpus")),
                "--workdir", str(cfg("workspace")),
                "--security-opt", "no-new-privileges",
                "--cap-drop", "ALL"]
        if env_path:
            argv += ["--env-file", env_path]
        argv += [str(cfg("image")), "sleep", "infinity"]
        try:
            r = subprocess.run(argv, capture_output=True, timeout=120)
        except Exception as e:
            _force_rm(rt, name)
            raise RuntimeError(f"container sandbox start failed: {type(e).__name__}: {e}") from None
        finally:
            _unlink(env_path)
        if r.returncode != 0:
            _force_rm(rt, name)
            msg = " ".join(r.stderr.decode(errors="replace").split())[:200]
            raise RuntimeError(f"container sandbox start failed: {msg or 'runtime returned ' + str(r.returncode)}")
        try:
            yield name
        finally:
            _force_rm(rt, name)
    finally:
        _unlink(env_path)


def drs(did, cmd, timeout=300, env=None):
    """Run one bash command in the container: (exit code, text between the last <<< and >>>, else output).
    A timeout force-removes the container and returns 124. Env values reach the runtime only through a temp 0600 --env-file."""
    rt = _require_runtime()
    name = str(did)
    env_path = _env_file(env or {})
    try:
        argv = [rt, "exec"]
        if env_path:
            argv += ["--env-file", env_path]
        argv += [name, "bash", "-c", cmd]
        try:
            r = subprocess.run(argv, capture_output=True, timeout=max(1, timeout))
        except subprocess.TimeoutExpired as e:
            _force_rm(rt, name)
            text = _marker_text(e.stdout or b"", e.stderr or b"")
            if not text.strip():
                text = f"container command timed out after {int(timeout)}s"
            return 124, text
        except Exception as e:
            _force_rm(rt, name)
            raise RuntimeError(f"container sandbox command failed: {type(e).__name__}: {e}") from None
        return r.returncode, _marker_text(r.stdout or b"", r.stderr or b"")
    finally:
        _unlink(env_path)


def put(did, path, data):
    """Write raw bytes or a local file's bytes to a path in the container."""
    if isinstance(data, pathlib.Path):
        data = data.read_bytes()
    rt = _require_runtime()
    parent = os.path.dirname(str(path)) or "/"
    cmd = f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(str(path))}"
    try:
        r = subprocess.run([rt, "exec", "-i", str(did), "sh", "-c", cmd], input=data, capture_output=True, timeout=600)
    except Exception as e:
        _force_rm(rt, str(did))
        raise RuntimeError(f"container sandbox upload failed: {path}: {type(e).__name__}: {e}") from None
    if r.returncode != 0:
        msg = " ".join(r.stderr.decode(errors="replace").split())[:200]
        raise RuntimeError(f"container sandbox upload failed: {path}: {msg}")
    return True


def get(did, path):
    """Read raw bytes of a file from the container."""
    rt = _require_runtime()
    try:
        r = subprocess.run([rt, "exec", str(did), "sh", "-c", f"cat {shlex.quote(str(path))}"], capture_output=True, timeout=600)
    except Exception as e:
        _force_rm(rt, str(did))
        raise RuntimeError(f"container sandbox download failed: {path}: {type(e).__name__}: {e}") from None
    if r.returncode != 0:
        msg = " ".join(r.stderr.decode(errors="replace").split())[:200]
        raise RuntimeError(f"container sandbox download failed: {path}: {msg}")
    return r.stdout
