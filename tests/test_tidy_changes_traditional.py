"""tidy_changes reads ignored entries with --ignored=traditional: a fully ignored dir is one entry, same as --ignored=matching gave, and a regen dir is still classed regen."""
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.core import clean  # noqa: E402


class Env:
    def __init__(self): self.modes = []
    def gq(self, d, *a):
        self.modes.append(a[-1])
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(d), *a], capture_output=True, text=True,
                           errors="surrogateescape", stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else None


def test_tidy_changes_collapses_ignored_dirs(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    (wt / ".gitignore").write_text("node_modules/\n*.log\n")
    (wt / "a.txt").write_text("x")
    subprocess.run(["git", "-C", str(wt), "add", "a.txt", ".gitignore"], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], check=True)
    (wt / "node_modules" / "pkg").mkdir(parents=True)
    (wt / "node_modules" / "pkg" / "i.js").write_text("y")
    (wt / "build.log").write_text("z")
    env = Env()
    bad, ignored, regen = clean.tidy_changes(wt, env)
    assert env.modes == ["--ignored=traditional"]
    assert bad is False
    assert sorted(ignored) == ["build.log"]
    assert regen == ["node_modules"]
