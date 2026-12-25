"""Devin cloud sandbox provider: `devin cloud drs run` runs commands, files move as base64 chunks; create (pick), upload (put), exec (drs) and """
from __future__ import annotations

import base64, dataclasses, json, pathlib, re, shlex, subprocess, time

from .base import BoxInfo, BoxSpec, no_call, size_reply

CHUNK, MAX_IN = 20000, 3_000_000   # drs run takes ~20 KB of base64 per call (50 KB fails), ~5 s each: bigger inputs come by public URL from `run:` (the sandbox has internet and sudo)


@dataclasses.dataclass(frozen=True)
class ExecResult:
    """The outcome of one command run inside a box."""

    rc: int
    stdout: str
    stderr: str
    duration_s: float


def drs(did, cmd, timeout=300, tries=3):
    """One `drs run` call. Empty or non-JSON output (seen under load) is retried with backoff; the last err."""
    err = ""
    for n in range(tries):
        if n: time.sleep(5 * 3 ** n)
        try:
            r = subprocess.run(["devin", "cloud", "drs", "run", "--devin-id", did, "--timeout", str(timeout), "--command", cmd],
                               capture_output=True, text=True, timeout=timeout + 60)
            d = json.loads(r.stdout)["response"]
        except Exception as e:
            err = f"{type(e).__name__}: {e} | rc={getattr(r, 'returncode', '?')} stderr={getattr(r, 'stderr', '')[-200:]!r} stdout={getattr(r, 'stdout', '')[:100]!r}" if 'r' in dir() else repr(e)
            continue
        m = re.findall(r"<<<(.*?)>>>", d.get("stdout", ""), re.S)
        return d.get("exit_code"), (m[-1] if m else d.get("stdout", ""))
    raise RuntimeError(f"drs failed after {tries} tries: {err[:300]}")


def pick(state, host_repo, fresh=False):
    """A sandbox that still answers (ids kept in the state file), else a new one on a public host repo."""
    ids = state.read_text().split() if state.exists() else []
    for did in ([] if fresh else ids):
        try:
            if drs(did, "echo '<<<ok>>>'", 30)[1] == "ok": return did
        except Exception: pass
    r = subprocess.run(["devin", "cloud", "drs", "sandbox-create", "--repo", host_repo], capture_output=True, text=True, timeout=120)
    try: did = "devin-" + json.loads(r.stdout)["session_id"]
    except Exception: raise RuntimeError("sandbox-create: " + ((r.stderr or r.stdout or "no output").strip()[:200] or f"rc={r.returncode}").replace("\n", " ")) from None
    state.write_text(did + "\n")   # track one sandbox; a new one is made only when none answers
    return did


def put(did, path, data):
    """Upload in chunks; a size mismatch (a dropped append, seen 12-16) redoes the whole upload once."""
    b = base64.b64encode(data).decode()
    for _ in range(2):
        drs(did, f"rm -f {path}.b64; echo '<<<>>>'")
        off = 0
        for _ in range(6):   # append from the size the sandbox reports, so a dropped chunk is resent, not the whole upload
            for i in range(off, len(b), CHUNK):
                drs(did, f"printf %s '{b[i:i + CHUNK]}' >> {path}.b64; echo '<<<>>>'")
            off = size_reply(drs, did, f"echo '<<<'$(wc -c < {path}.b64)'>>>'", 300, f"upload of {path}")
            if off == len(b): break
            off = off // CHUNK * CHUNK
            drs(did, f"head -c {off} {path}.b64 > {path}.t && mv {path}.t {path}.b64; echo '<<<>>>'")
        if drs(did, f"base64 -d {path}.b64 > {path} && rm {path}.b64; echo '<<<'$(wc -c < {path})'>>>'")[1] == str(len(data)): return True
    return False


def get(did, path):
    size = size_reply(drs, did, f"base64 -w0 {path} > {path}.b64; echo '<<<'$(wc -c < {path}.b64)'>>>'", 300, f"download of {path}")
    parts = [drs(did, f"echo '<<<'$(tail -c +{i + 1} {path}.b64 | head -c {CHUNK})'>>>'")[1] for i in range(0, size, CHUNK)]
    return base64.b64decode("".join(parts))


class DevinProvider:
    """Devin boxes behind the seven-call provider interface; delete, list and cost raise naming the missing."""

    name = "devin"

    def __init__(self, state, host_repo, fresh=False):
        self.state, self.host_repo, self.fresh = state, host_repo, fresh

    def create(self, spec: BoxSpec) -> BoxInfo:
        did = pick(self.state, self.host_repo, self.fresh)
        return BoxInfo(box_id=did, provider=self.name, project=spec.project, size=spec.size, created_at=time.time())

    def upload(self, box_id: str, local_path: str, remote_path: str) -> None:
        if not put(box_id, remote_path, pathlib.Path(local_path).read_bytes()): raise RuntimeError("upload size mismatch")

    def exec(self, box_id: str, argv, *, env=None, timeout_s=None) -> ExecResult:
        start = time.monotonic()
        rc, out = drs(box_id, shlex.join([str(a) for a in argv]), timeout_s if timeout_s is not None else 300)
        return ExecResult(rc=rc, stdout=out, stderr="", duration_s=time.monotonic() - start)

    def fetch(self, box_id: str, remote_path: str, local_path: str) -> None:
        dest = pathlib.Path(local_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(get(box_id, remote_path))

    delete = no_call("has no box delete")
    list = no_call("has no box list")
    cost = no_call("has no per-box cost")
