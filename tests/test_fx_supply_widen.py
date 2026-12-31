"""fx-supply-widen-1226: branch-touched modules held 2 days, an old pass retaken when its module changed, fill sweeps not refused by done/ dup."""
import os, subprocess, time, types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *a, env=None):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, env=e)
    return r.stdout if r.returncode == 0 else None


def _fake_env(repo):
    def git(r, *a):
        return _git(r, *a) or ""
    def gq(r, *a):
        return _git(r, *a)
    return types.SimpleNamespace(
        ROOT=None, tidy_base=lambda r: "main", git=git, gq=gq,
        vendored=lambda r, b, ps: set(), marked=lambda r, b, p: False,
        sw=types.SimpleNamespace(covers=lambda n, x: False, _files_named=lambda t: set()),
    )


def _mkrepo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    big = "x" * 3000
    for m in ("a.py", "b.py", "c.py"):
        (repo / m).write_text(big)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def test_branch_touched_two_days_only(tmp_path):
    from swarm.core import supply as Q
    repo = _mkrepo(tmp_path)
    now = time.time()
    _git(repo, "checkout", "-q", "-b", "lane/old", "main")
    (repo / "a.py").write_text("y" * 3000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "old touch", env={"GIT_COMMITTER_DATE": "@%d" % (time.time() - 3 * 86400), "GIT_AUTHOR_DATE": "@%d" % (time.time() - 3 * 86400)})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "lane/new", "main")
    (repo / "b.py").write_text("z" * 3000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "new touch")
    _git(repo, "checkout", "-q", "main")
    env = _fake_env(repo)
    mods, room = Q.supply_repo(str(repo), [], {}, [], now, env=env)
    out = list(mods)
    assert "a.py" in out, "branch-touched 3 days ago must be retakeable"
    assert "b.py" not in out, "branch-touched now must stay refused"
    assert "c.py" in out


def test_old_pass_retaken_only_when_the_module_changed(tmp_path):
    from swarm.core import supply as Q
    repo = _mkrepo(tmp_path)
    now = time.time()
    t_old = now - 4 * 86400
    # the pass's own branch holds its edit of c.py; another lane touches c.py after the pass
    _git(repo, "checkout", "-q", "-b", "lane/supply-pass-20260101-swarm", "main")
    (repo / "c.py").write_text("w" * 3000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pass edit", env={"GIT_COMMITTER_DATE": "@%d" % (now - 3 * 86400), "GIT_AUTHOR_DATE": "@%d" % (now - 3 * 86400)})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "lane/other", "main")
    (repo / "c.py").write_text("v" * 3000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "other edit", env={"GIT_COMMITTER_DATE": "@%d" % (now - 3 * 86400), "GIT_AUTHOR_DATE": "@%d" % (now - 3 * 86400)})
    _git(repo, "checkout", "-q", "main")
    env = _fake_env(repo)
    passes = {"supply-pass-20260101": (t_old, False, "c.py")}
    mods, room = Q.supply_repo(str(repo), [], passes, [], now, env=env)
    out = list(mods)
    assert "c.py" in out, "module changed since the old pass must be retakeable"
    # unchanged module: still refused
    passes2 = {"supply-pass-20260101": (t_old, False, "b.py")}
    mods2, _ = Q.supply_repo(str(repo), [], passes2, [], now, env=env)
    out2 = list(mods2)
    assert "b.py" not in out2, "unchanged module keeps its 14-day pass memory"
    assert "a.py" in out2
    # a young pass (< 3 days) blocks even when the module changed
    passes3 = {"supply-pass-20260101": (now - 86400, False, "a.py")}
    mods3, _ = Q.supply_repo(str(repo), [], passes3, [], now, env=env)
    out3 = list(mods3)
    assert "a.py" not in out3
    # an open pass blocks whatever its age
    passes4 = {"supply-pass-20260101": (t_old, True, "a.py")}
    mods4, _ = Q.supply_repo(str(repo), [], passes4, [], now, env=env)
    assert "a.py" not in list(mods4)



def _fill_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fillmod_probe", os.path.join(REPO, "src/swarm/fill.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _kind_text():
    m = _fill_module()
    return m.KIND["hunt"], m.TAIL


def test_fill_dup_done_young_no_longer_refuses_a_fresh_sweep(swarm_stack, tmp_path):
    import subprocess, sys
    from conftest import lane
    st = swarm_stack({"any": lane()}, repos={"workspace": str(tmp_path) + "/", "public": ["repo"], "extra_private": []})
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    (repo / "f.py").write_text("x = 1\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "base")
    cwd = str(repo)
    ktext, tail = _kind_text()
    brief = f"cwd: {cwd}\nlane: any\n{ktext}{tail}"
    done = st.root / "done"
    done.mkdir(parents=True, exist_ok=True)
    (done / "hunt-repo-20250101.md").write_text(brief)
    os.utime(done / "hunt-repo-20250101.md", (time.time(), time.time()))
    _git(repo, "commit", "-q", "--allow-empty", "-m", "outside commit")
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    p = subprocess.run([sys.executable, os.path.join(REPO, "src/swarm/fill.py"), "r1", "hunt"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    q = list((st.root / "queue").glob("hunt-repo-*.md"))
    assert q, (p.stdout, p.stderr)


def test_fill_dup_taken_still_refuses(swarm_stack, tmp_path):
    import subprocess, sys
    from conftest import lane
    st = swarm_stack({"any": lane()}, repos={"workspace": str(tmp_path) + "/", "public": ["repo"], "extra_private": []})
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    (repo / "f.py").write_text("x = 1\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "base")
    cwd = str(repo)
    ktext, tail = _kind_text()
    brief = f"cwd: {cwd}\nlane: any\n{ktext}{tail}"
    taken = st.root / "taken"
    taken.mkdir(parents=True, exist_ok=True)
    (taken / "hunt-repo-20251225.md").write_text(brief)
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    p = subprocess.run([sys.executable, os.path.join(REPO, "src/swarm/fill.py"), "r1", "hunt"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    q = list((st.root / "queue").glob("hunt-repo-*.md"))
    assert not q, (p.stdout, q)
    assert "active=1" in p.stdout, p.stdout


def test_the_swarms_own_commits_are_known_by_the_trailers_of_its_lanes():
    authors = _fill_module().swarm_authors
    own = authors({"lanes": {"a": {"cap": 1, "trailer": "Model X <x@example.com>", "trailer_by_model": {"m": "Model Y <y@example.com>"}}, "b": {"cap": 0, "trailer": "Model Z <z@example.com>"}}})
    commit = lambda name: bool(own.search(f"fix it\n\nCo-Authored-By: {name} <n@example.com>"))
    assert commit("Model X") and commit("Model Y") and not commit("Model Z") and not commit("Model X Pro")
    assert not authors({"lanes": {}}).search("Co-Authored-By: Model X <x@example.com>")


def test_empty_queue_refills_owned_modules_despite_finished_passes(tmp_path, monkeypatch):
    from swarm.core import supply as Q
    repo = _mkrepo(tmp_path)
    for name in ("small.py", "wallet.py", "private.py"):
        (repo / name).write_text("x" * 1200)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "small modules")
    env = _fake_env(repo)
    now = time.time()
    env.ROOT = tmp_path
    done = tmp_path / "done"
    done.mkdir()
    for i in range(9):
        f = done / f"supply-old-{i}.md"
        f.write_text(f"cwd: {repo}\npaths: old{i}.py\n")
        t = now - (2 * 86400 if i < 3 else 3600)
        os.utime(f, (t, t))
    others = ["retired", "unknown", "restricted", "held"]
    for name in others:
        (tmp_path / name).mkdir()
        _git(tmp_path / name, "init", "-q")
    site = {"owners": {"desk": ["repo", "retired", "restricted", "held"]},
            "supply_words": ["wallet"], "supply_only": {"repo": "^(?!private)"}}
    monkeypatch.setattr(Q._config, "site", site.get)
    env.sw.load = lambda: {"schedule": {"total": 3}, "fill": {"surge_max": 2}, "site": site,
                           "repos": {"unowned": ["retired"]},
                           "landing": {"auto": [str(repo)] + [str(tmp_path / n) for n in others]}}
    env.sw.drain_rate = lambda *a: 0
    env.queued_count = lambda: 0
    env.supply_lanes = lambda *a: ["paid"]
    env.read = env.landed_file = lambda p: ""
    fm = _fill_module()
    fm.CONF = {**env.sw.load(), "lanes": {}, "kinds": {}}
    fm.LANDING = fm.landing()
    fm.UNOWNED, fm.PRIVATE, fm.HOLD = {"retired"}, {"restricted"}, {str(tmp_path / "held")}
    env.fillmod = lambda: fm
    scanned, added = [], []
    def scan(r, *args, **kwargs):
        scanned.append(r)
        return Q.supply_repo(r, *args, env=env, **kwargs)
    env.supply_repo = scan
    env.add_brief = lambda tid, text: added.append(text) is None
    result = Q.supply({}, now, env=env)
    assert len(added) == 4, result
    assert scanned == [str(repo)]
    assert {t.split("paths: ")[1].splitlines()[0] for t in added} == {"a.py", "b.py", "c.py", "small.py"}
    assert all("Bug hunt" in t or "Security pass" in t for t in added)


def test_a_pass_own_recent_branch_does_not_hold_its_module_below_the_floor(tmp_path):
    from swarm.core import supply as Q
    repo = _mkrepo(tmp_path)
    now = time.time()
    t_old = now - 4 * 86400
    # another commit (on main) changed c.py after the pass, while the pass's own branch is recent
    _git(repo, "checkout", "-q", "-b", "lane/supply-pass-20260101-swarm", "main")
    (repo / "c.py").write_text("w" * 3000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pass edit")
    _git(repo, "checkout", "-q", "main")
    (repo / "c.py").write_text("v" * 3000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "later change")
    env = _fake_env(repo)
    passes = {"supply-pass-20260101": (t_old, False, "c.py")}
    mods, _ = Q.supply_repo(str(repo), [], passes, [], now, floor=True, env=env)
    out = list(mods)
    assert "c.py" in out, "a pass's own unmerged branch must not hold its module from a floor retake"
