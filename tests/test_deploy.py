"""A release is built from a commit, goes live by one link, can be undone, and never moves the state."""
import pathlib, subprocess, sys
import pytest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from swarm.core import release as deploy
from swarm.core import state as core_state
import types


def commit(repo, text, msg):
    (repo / "src/swarm/core").mkdir(parents=True, exist_ok=True)
    for d in ("src/swarm", "src/swarm/core"): (repo / d / "__init__.py").touch()
    (repo / "src/swarm/core/paths.py").write_text((deploy.CODE / "src/swarm/core/paths.py").read_text())
    (repo / "app.py").write_text(text)
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg]): subprocess.run(["git", "-C", repo, *c], check=True)
    return subprocess.check_output(["git", "-C", repo, "rev-parse", "--short=12", "HEAD"], text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "SMOKE", "import app"); monkeypatch.delenv("SWARM_ROOT", raising=False)
    subprocess.run(["git", "init", "-qb", "main", tmp_path], check=True)
    (tmp_path / ".gitignore").write_text("/releases\n/current\n/queue\n"); (tmp_path / "queue").mkdir()
    return tmp_path


def test_deploy_outside_a_checkout_says_so(tmp_path):
    """An installed wheel has no commits to release from: say that, not a traceback about the state folder."""
    with pytest.raises(SystemExit, match="not a git checkout"):
        deploy.main(types.SimpleNamespace(list=False, back=False, sha="HEAD"), root=tmp_path / "new")


def test_a_wheel_install_is_the_installed_swarm(tmp_path, monkeypatch):
    """A wheel has no release tree to name its state folder; refusing it as a copy would leave it unable to run."""
    from swarm.core import paths
    monkeypatch.setattr(paths, "ROOT", tmp_path); monkeypatch.setattr(paths, "WHEEL", True)
    assert paths.installed()


def test_deploy_back_and_state(repo):
    shas = [commit(repo, f"import sys; sys.path.insert(0, 'src')\nfrom swarm.core.paths import CODE, ROOT\nV = {n}\n", str(n)) for n in (1, 2, 3)]
    for s in shas: deploy.point(deploy.build(s, repo), "deploy", repo)
    say = lambda: subprocess.check_output([sys.executable, "-c", "import app; print(app.V, app.ROOT, app.CODE.name)"], cwd=repo / "current", text=True).split()
    assert say() == ["3", str(repo), shas[2]]   # code from the release, state from the checkout
    assert deploy.back(repo) == shas[1] and say()[0] == "2"
    assert deploy.back(repo) == shas[0] and say()[0] == "1"
    with pytest.raises(SystemExit): deploy.back(repo)
    deploy.point(deploy.build("main", repo), "deploy", repo)
    assert say()[0] == "3" and deploy.back(repo) == shas[0]   # back returns to what was live, not to the newest older commit


def test_a_running_process_keeps_its_release(repo):
    a = commit(repo, "import pathlib, sys; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / 'src')); from swarm.core import paths\nprint('ready', flush=True)\ninput()\nimport late; print(late.V)\n", "a"); (repo / "late.py").write_text("V = 'a'\n"); a = commit(repo, (repo / "app.py").read_text(), "a2")
    monkey = deploy.SMOKE; deploy.SMOKE = "pass"
    try:
        deploy.point(deploy.build(a, repo), "deploy", repo)
        p = subprocess.Popen([sys.executable, str(repo / "current" / "app.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "ready", "the process did reach its first input"
        (repo / "late.py").write_text("V = 'b'\n"); b = commit(repo, (repo / "app.py").read_text() + "# b\n", "b")
        deploy.point(deploy.build(b, repo), "deploy", repo)
        assert p.communicate("\n", timeout=20)[0].strip() == "a"
    finally: deploy.SMOKE = monkey


def test_broken_release_changes_nothing(repo):
    good = commit(repo, "V = 1\n", "good"); deploy.point(deploy.build(good, repo), "deploy", repo)
    commit(repo, "import nothing_like_this\n", "bad")
    with pytest.raises(SystemExit): deploy.build("main", repo)
    assert deploy.current(repo) == good and [p.name for p in (repo / "releases").iterdir() if p.is_dir()] == [good]


def test_old_releases_go_but_the_running_one_stays(repo, monkeypatch):
    monkeypatch.setattr(deploy, "GRACE_S", -120)
    first = commit(repo, "V = 0\n", "0"); deploy.point(deploy.build(first, repo), "deploy", repo)
    (repo / "releases" / "RUNNING").write_text(first)
    for n in range(1, deploy.KEEP + 3): deploy.point(deploy.build(commit(repo, f"V = {n}\n", str(n)), repo), "deploy", repo)
    kept = [p.name for p in (repo / "releases").iterdir() if p.is_dir()]
    assert first in kept and len(kept) == deploy.KEEP + 1
    for _ in range(deploy.KEEP + 1): last = deploy.back(repo)
    assert (repo / "current" / "app.py").read_text() == "V = 1\n" and last == deploy.current(repo)   # a pruned release is built again


def test_a_release_live_in_the_last_day_is_not_pruned(repo):
    shas = [commit(repo, f"V = {n}\n", str(n)) for n in range(deploy.KEEP + 2)]
    for s in shas: deploy.point(deploy.build(s, repo), "deploy", repo)
    assert all((repo / "releases" / s).is_dir() for s in shas)


def test_the_check_runs_like_a_timer_and_an_unverified_release_is_rebuilt(repo, monkeypatch):
    cli = repo / "swarm"
    cli.write_text("#!/bin/sh\n[ -z \"$SWARM_UV_RUN$VIRTUAL_ENV\" ]\n"); cli.chmod(0o755)
    a = commit(repo, "V = 1\n", "a")
    monkeypatch.setenv("SWARM_UV_RUN", "1"); monkeypatch.setenv("VIRTUAL_ENV", "/x")
    half = repo / "releases" / a; half.mkdir(parents=True); (half / "app.py").write_text("broken(")   # a deploy killed half way
    assert deploy.build(a, repo) == a and (half / "app.py").read_text() == "V = 1\n"
    cli.write_text("#!/bin/sh\nexit 2\n"); b = commit(repo, "V = 2\n", "b")
    with pytest.raises(SystemExit): deploy.build(b, repo)
    assert not (repo / "releases" / b).exists()


def test_a_quarantined_duty_gets_a_new_try_in_a_new_release(monkeypatch):
    import types
    from swarm import ops_loop
    monkeypatch.setattr(ops_loop, "tele", lambda: types.SimpleNamespace(log_step=lambda *a: None))   # no write to the live telemetry db
    def duty(st): return "ran"
    src = duty.__code__.co_filename
    old = src.replace("/tests/", "/releases-old/tests/")
    assert ops_loop.guard_duty({"quarantine": {"duty": ops_loop._mtimes([src])}}, duty) is None
    assert ops_loop.guard_duty({"quarantine": {"duty": {old: 0}}}, duty) == "ran"


def test_a_release_runs_on_its_own_pinned_environment(repo, monkeypatch):
    (repo / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0"\nrequires-python = ">=3.11"\n')
    subprocess.run(["uv", "lock", "-q", "--offline"], cwd=repo, check=True)
    monkeypatch.setattr(deploy, "SMOKE", "import sys; assert '.venv' in sys.prefix, sys.prefix")
    landing = repo / "src" / "swarm" / "core" / "landing"; landing.mkdir(parents=True); (landing / "ready.py").write_text("")
    a = commit(repo, "V = 1\n", "a"); deploy.point(deploy.build(a, repo), "deploy", repo)
    assert deploy.behind(repo) == 0
    env = repo / "releases" / a / ".venv"
    (env / "BUILT").unlink(); (env / "bin" / "python").unlink(); deploy.build(a, repo)
    assert (env / "bin" / "python").exists()   # a sync that was cut off is finished before the release is used again
    tool = env.parent / "tool.py"   # started through `current`, a process stays in the release it started from when `current` moves
    tool.write_text(f"import sys; sys.path.insert(0, {str(deploy.CODE / 'src')!r}); from swarm.core.config import reexec_uv; reexec_uv(__file__); print(sys.prefix)")
    r = subprocess.run([repo / "current" / ".venv" / "bin" / "python", repo / "current" / "tool.py"], capture_output=True, text=True); assert r.stdout.strip() == str(env), r.stderr
    (landing / "ready.py").write_text("import nothing_like_this\n"); commit(repo, "V = 2\n", "b")
    with pytest.raises(SystemExit, match="outside"): deploy.build("main", repo)
    assert deploy.current(repo) == a and deploy.behind(repo) == 1


def test_the_companion_repo_is_installed_only_when_named_and_its_commit_is_a_live_ref(tmp_path, configure):
    calls, ran = [], []

    def git(repo, *a):
        calls.append(a)
        return "abc123\n" if a[:2] == ("rev-parse", "HEAD") else ""

    env = types.SimpleNamespace(WS=tmp_path, DRY=False, git=git, log_line=lambda *a: None,
                                run=lambda *a, **k: ran.append((a, k.get("cwd"))) or (0, ""))
    configure({"ops.companion_repo": "", "ops.companion_install": []})
    assert core_state.deploy_companion(env=env) == [] and not calls and not ran
    configure({"ops.companion_repo": "tools", "ops.companion_install": ["./install.sh"]})
    assert core_state.deploy_companion(env=env) == []
    assert ("update-ref", "refs/swarm-live/companion", "abc123") in calls
    assert [cwd for a, cwd in ran if a == ("./install.sh",)][0].endswith("/main")


def test_drift_skip_waits_for_this_repos_landing_batch_not_another_repos(tmp_path):
    root = tmp_path / "swarm"; (root / "taken").mkdir(parents=True)
    env = types.SimpleNamespace(ROOT=root, sr=types.SimpleNamespace(raw_cells=lambda f: []), status_file=lambda root: root / "STATUS.tsv",
                                sw=types.SimpleNamespace(load=lambda: {"lanes": {}}))
    (root / "taken" / "landhost-other-202612291200.md").write_text(f"cwd: {tmp_path / 'other'}\nlane: any\n\nland\n")
    assert core_state.drift_skip(env=env) == []
    (root / "taken" / "landhost-swarm-202612291200.md").write_text(f"cwd: {root}\nlane: any\n\nland\n")
    assert core_state.drift_skip(env=env) == ["landhost-swarm-202612291200 is landing this repo"]


def test_drift_swarm_records_the_running_swarm_commit_as_a_live_ref(tmp_path):
    calls = []

    def git(repo, *a):
        calls.append(a)
        return {"status": "", "rev-list": "deadbeef\n", "diff": ""}.get(a[0], "")

    def run(*a, **k):
        if a[:3] == ("systemctl", "--user", "show"):
            return 0, "2026-12-20 00:00:00 UTC"
        if a[0] == "date":
            return 0, "1700000000"
        if a[:3] == ("systemctl", "--user", "is-active"):
            return 0, ""
        return 0, ""

    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, git=git, run=run, log_line=lambda *a: None,
                                deploy=types.SimpleNamespace(running=lambda root: None, current=lambda root: None))
    core_state.drift_swarm({}, env=env)
    assert ("update-ref", "refs/swarm-live/swarm", "deadbeef") in calls


def test_drift_swarm_skips_modified_due_tsv_and_names_dirty_code(tmp_path):
    subprocess.run(["git", "init", "-qb", "main", tmp_path], check=True)
    (tmp_path / "DUE.tsv").write_text("a\n"); (tmp_path / "code.py").write_text("x=1\n")
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(tmp_path), *c], check=True)
    (tmp_path / "DUE.tsv").write_text("b\n")

    def git(repo, *a):
        if a[:2] == ("status", "--porcelain"):
            return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True).stdout.strip()
        return {"rev-list": "deadbeef\n", "diff": ""}.get(a[0], "")

    def run(*a, **k):
        if a[:3] == ("systemctl", "--user", "show"): return 0, "2026-12-20 00:00:00 UTC"
        if a[0] == "date": return 0, "1700000000"
        if a[:3] == ("systemctl", "--user", "is-active"): return 0, ""
        return 0, ""

    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, git=git, run=run, log_line=lambda *a: None,
                                deploy=types.SimpleNamespace(running=lambda root: None, current=lambda root: None))
    assert core_state.drift_swarm({}, env=env) == []
    (tmp_path / "code.py").write_text("x=2\n")
    assert core_state.drift_swarm({}, env=env) == ["swarm checkout has uncommitted code: code.py"]
