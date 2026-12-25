"""Box spec and info records shared by the sandbox box providers; stdlib only: create, move files, run, list/delete and report cost."""
from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class BoxSpec:
    """What a caller needs from a box."""

    size: str
    image: str
    need: str = "plain"
    project: str = ""
    required_refs: tuple[str, ...] = ()
    required_files: tuple[str, ...] = ()


@dataclasses.dataclass
class BoxInfo:
    """What a provider knows about one box."""

    box_id: str
    provider: str
    project: str
    size: str
    created_at: float
    busy: bool = False
    cost_usd: float = 0.0


def no_call(msg):
    """A provider method that raises NotImplementedError naming this provider and the service call it lacks."""
    def missing(self, *a, **k): raise NotImplementedError(f"{self.name}: the service {msg}")
    return missing

def http(method, url, data=None, headers=None, timeout=60, opener=None):
    """One box HTTP call: (status, body bytes); 4xx/5xx come back as (code, error body) for caller-specific."""
    import urllib.error, urllib.request
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as r: return r.status, r.read()
    except urllib.error.HTTPError as e: return e.code, e.read()


def box_reply(drs, did, cmd, timeout, what):
    """The box's non-empty reply to a command; empty replies (seen under load) are retried 3 times."""
    for _ in range(3):
        if got := (drs(did, cmd, timeout)[1] or "").strip(): return got
    raise RuntimeError(f"box gave no size for {what} after 3 tries: empty reply")


def reply_size(got, what):
    try: return int(got)
    except ValueError: raise RuntimeError(f"box gave a non-numeric size for {what}: {got[:60]!r}") from None


def size_reply(drs, did, cmd, timeout, what):
    """A numeric size read from the box."""
    return reply_size(box_reply(drs, did, cmd, timeout, what), what)
