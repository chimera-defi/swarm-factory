"""Public mirror status line read from mirror.json in the state root."""
import datetime as dt
import json
import pathlib
import subprocess
import time


def _age(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def _epoch(ts):
    if isinstance(ts, (int, float)):
        return float(ts)
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def line(root, now=None):
    """One status line for the public mirror, or '' when mirror.json is absent or unreadable."""
    try:
        rec = json.loads((pathlib.Path(root) / "mirror.json").read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(rec, dict):
        return ""
    if rec.get("error"):
        sha = str(rec.get("public_sha") or "")[:10]
        ts = _epoch(rec.get("synced_at"))
        if not rec.get("synced_at"):
            tail = "never synced"
        else:
            age = _age((now or time.time()) - ts) if ts is not None else "?"
            tail = f"public {sha} synced {age} ago" if sha else f"synced {age} ago"
        return f"public mirror FAILED {str(rec['error'])[:200]}; {tail}"
    sha = str(rec.get("main_sha") or rec.get("public_sha") or "")[:10]
    ts = _epoch(rec.get("synced_at"))
    age = _age((now or time.time()) - ts) if ts is not None else "?"
    ahead = "?"
    try:
        # With no recorded commit, "..main" would count from HEAD and read as up to date.
        r = subprocess.run(["git", "-C", str(root), "rev-list", "--count", f"{rec.get('main_sha') or 'unknown'}..main"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            ahead = r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return f"public mirror synced {sha} {age} ago, main {ahead} commits ahead"
