"""A not-landed tidy proof is cached by repo, branch tip and base head; a moved branch head or base head re-proves it."""
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.core import clean  # noqa: E402


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *a],
                          check=True, capture_output=True, text=True).stdout


class Env:
    def __init__(self, root, repo):
        self.root, self.repo = root, repo
        self.calls = []
    def read(self, p, default=""):
        try: return pathlib.Path(p).read_text()
        except OSError: return default
    def put(self, name, text): (self.root / name).write_text(text)
    def status_file(self, r): return pathlib.Path(r) / "STATUS.tsv"
    def gq(self, d, *a):
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(d), *a], capture_output=True, text=True,
                           errors="surrogateescape", stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else None
    def landed_proof(self, repo, branch, base, status_file=None):
        self.calls.append(branch)
        r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", branch, base],
                           capture_output=True, text=True)
        return (r.returncode == 0, "" if r.returncode == 0 else "not merged")


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("x")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "init")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "b.txt").write_text("work")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "work")
    git(repo, "checkout", "-q", "main")
    return repo


def test_a_not_landed_proof_is_cached_until_a_head_moves(tmp_path):
    repo = _repo(tmp_path); root = tmp_path / "swarm"; root.mkdir()
    e = Env(root, repo)
    branch = "lane/foo-swarm"
    assert clean._landed_proof(repo, branch, "main", None, e) == (False, "not merged")
    assert e.calls == [branch]
    e.calls.clear()
    assert clean._landed_proof(repo, branch, "main", None, e) == (False, "not merged")
    assert e.calls == [], "the same heads must re-prove nothing"
    tip = git(repo, "rev-parse", branch).strip()
    neg = clean._proof_neg(e)
    assert any(k.endswith("\t" + tip + "\t" + git(repo, "rev-parse", "main").strip()) for k in neg)


def test_a_moved_branch_head_re_proves(tmp_path):
    repo = _repo(tmp_path); root = tmp_path / "swarm"; root.mkdir()
    e = Env(root, repo)
    branch = "lane/foo-swarm"
    clean._landed_proof(repo, branch, "main", None, e)
    e.calls.clear()
    git(repo, "checkout", "-q", branch)
    (repo / "c.txt").write_text("more")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "more")
    git(repo, "checkout", "-q", "main")
    clean._landed_proof(repo, branch, "main", None, e)
    assert e.calls == [branch], "a moved branch head must re-prove"


def test_a_moved_base_head_re_proves(tmp_path):
    repo = _repo(tmp_path); root = tmp_path / "swarm"; root.mkdir()
    e = Env(root, repo)
    branch = "lane/foo-swarm"
    clean._landed_proof(repo, branch, "main", None, e)
    e.calls.clear()
    (repo / "m.txt").write_text("main moves")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "main moves")
    clean._landed_proof(repo, branch, "main", None, e)
    assert e.calls == [branch], "a moved base head must re-prove"
