"""core/mirror: the FAILED line still says what is public and how old the last good sync is."""
import datetime as dt
import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.core import mirror  # noqa: E402


def write(root, rec):
    root.mkdir(parents=True, exist_ok=True)
    (root / "mirror.json").write_text(json.dumps(rec))


def test_failed_mirror_keeps_the_last_good_public_sync(tmp_path):
    root = tmp_path / "swarm"
    sha = "0123456789abcdef0123456789abcdef01234567"
    write(root, {"error": "push rejected", "public_sha": sha, "synced_at": "2026-12-26T10:00:00Z",
                 "main_sha": "ffffffffffffffffffffffffffffffffffffffff"})
    now = dt.datetime.fromisoformat("2026-12-26T10:05:00+00:00").timestamp()
    line = mirror.line(root, now=now)
    assert line == "public mirror FAILED push rejected; public 0123456789 synced 5m ago"


def test_failed_mirror_never_synced(tmp_path):
    root = tmp_path / "swarm"
    write(root, {"error": "no route to host", "public_sha": "0123456789abcdef0123456789abcdef01234567"})
    assert mirror.line(root, now=1e9) == "public mirror FAILED no route to host; never synced"
