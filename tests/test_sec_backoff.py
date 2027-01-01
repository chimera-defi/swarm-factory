# merged from test_bf_1095_secbackoff_1228.py
"""sec repeats back off by finished passes since the last outside commit (6 h, 24 h, weekly), and a repeat sec/supply brief names the files changed since the previous pass."""
import importlib.util, os, pathlib, re, subprocess, time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *a, env=None):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, env=e)
    return r.stdout if r.returncode == 0 else None


def _mkrepo(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("x" * 100)
    _git(repo, "add", "-A")
    e = dict(os.environ, GIT_AUTHOR_DATE="2020-01-01T00:00:00Z", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z")
    r = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stderr
    return repo


def _commit(repo, body, files=("z.py",), date=None):
    for f in files:
        p = repo / f; p.parent.mkdir(parents=True, exist_ok=True); p.write_text("y")
    _git(repo, "add", "-A")
    e = dict(os.environ)
    if date: e.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    r = subprocess.run(["git", "-C", str(repo), "commit", "-qm", body], capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stderr


SWARM_BODY = "Co-Authored-By: Swarm Lane <s@s>"
OUTSIDE = "human fix, no trailer"


def _fill_module():
    spec = importlib.util.spec_from_file_location("fillmod_1095", os.path.join(REPO, "src/swarm/fill.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    m.SWARM = re.compile(r"Co-Authored-By: Swarm Lane")
    return m


def _root(tmp_path):
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


def _done(root, stem, n, age):
    now = time.time()
    for i in range(n):
        f = root / "done" / f"{stem}-2026010{i}.md"
        f.write_text("cwd: %s\nlane: any\nwork\n" % root)
        t = now - age
        os.utime(f, (t, t))


def _add(fm, root, repo, tid="sec-repo"):
    fm.ROOT = root
    fm.UNOWNED, fm.PRIVATE, fm.HOLD, fm.LANDING = set(), [], set(), []
    fm.ONLY, fm.OWNED, fm.ROUND = None, set(), "t1"
    fm.DUE = None
    texts = []
    class FakeSw:
        def dup_of(self, *a, **k): return False
        def cmd_add(self, ns):
            texts.append(pathlib.Path(ns.file).read_text()); return True
        def header(self, b): return ("", "key")
    fm._swarm = lambda: FakeSw()
    fm.FLOOR = True
    n = fm.add(tid, str(repo), "any", "sec text")
    return n, texts


def test_outside_commit_since_last_pass_repeats_at_once(tmp_path):
    repo = _mkrepo(tmp_path); root = _root(tmp_path)
    _done(root, "sec-repo", 1, 3600)          # last pass an hour ago, inside the 6 h window
    _commit(repo, OUTSIDE, files=("b.py",))   # outside the swarm, since the last pass
    fm = _fill_module()
    n, texts = _add(fm, root, repo)
    assert n == 1, "an outside commit since the last pass repeats at once"


def test_swarm_only_commit_inside_the_window_is_refused(tmp_path):
    repo = _mkrepo(tmp_path); root = _root(tmp_path)
    _done(root, "sec-repo", 1, 3600)
    _commit(repo, SWARM_BODY, files=("b.py",))
    fm = _fill_module()
    n, texts = _add(fm, root, repo)
    assert n == 0, "swarm-only, still inside the repeat window: no repeat"


def test_repeat_backs_off_by_passes_since_the_last_outside_commit(tmp_path):
    d20 = "2026-12-08T00:00:00Z"
    cases = ((1, 1.9, 2.1), (2, 11.0, 13.0), (3, 23.0, 25.0))
    for k, inside, outside in cases:
        repo = _mkrepo(tmp_path / f"r{k}")
        root = _root(tmp_path / f"rt{k}")
        _commit(repo, OUTSIDE, files=("o.py",), date=d20)   # last outside commit, before the passes
        _done(root, "sec-repo", k, inside * 3600)
        _commit(repo, SWARM_BODY, files=("s.py",))          # only the swarm since the last pass
        fm = _fill_module()
        n, _ = _add(fm, root, repo)
        assert n == 0, f"{k} pass(es) since the outside commit: inside the step must refuse"
        root2 = _root(tmp_path / f"rt{k}b")
        _done(root2, "sec-repo", k, outside * 3600)
        fm2 = _fill_module()
        n2, _ = _add(fm2, root2, repo)
        assert n2 == 1, f"{k} pass(es) since the outside commit: past the step must queue"


def test_repeat_sec_brief_names_the_changed_files(tmp_path):
    repo = _mkrepo(tmp_path); root = _root(tmp_path)
    _done(root, "sec-repo", 1, 3600)
    _commit(repo, OUTSIDE, files=("b.py", "c/d.py"))
    fm = _fill_module()
    n, texts = _add(fm, root, repo)
    assert n == 1 and texts
    assert "b.py" in texts[0] and "c/d.py" in texts[0], texts[0]
    assert "not the whole repo" in texts[0], texts[0]
    assert "Changed since the last pass" in texts[0]


def test_repeat_brief_with_no_changed_file_keeps_the_old_text(tmp_path):
    repo = _mkrepo(tmp_path); root = _root(tmp_path)
    _done(root, "sec-repo", 1, 10 * 3600)     # last pass aged past the 6 h window, repo untouched since
    fm = _fill_module()
    n, texts = _add(fm, root, repo)
    assert n == 1 and texts, "untouched below the floor repeats once the window passed"
    assert "Changed since the last pass" not in texts[0], texts[0]


def test_repeat_note_lists_changed_files_and_stays_empty_without_them(tmp_path):
    repo = _mkrepo(tmp_path)
    _commit(repo, OUTSIDE, files=("k.py", "m/n.py"))
    fm = _fill_module()
    note = fm.repeat_note(str(repo), time.time() - 3600)
    assert "k.py" in note and "m/n.py" in note and "not the whole repo" in note
    assert fm.repeat_note(str(repo), time.time() + 3600) == ""
