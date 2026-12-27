"""A deploy snapshots the live routing config with the release; `--back` restores it only while nobody edited routing.json since."""
import hashlib, pathlib, subprocess, sys, types
import pytest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from swarm.core import release as deploy


def commit(repo, text, msg):
    (repo / "src/swarm/core").mkdir(parents=True, exist_ok=True)
    for d in ("src/swarm", "src/swarm/core"): (repo / d / "__init__.py").touch()
    (repo / "src/swarm/core/paths.py").write_text((deploy.CODE / "src/swarm/core/paths.py").read_text())
    (repo / "app.py").write_text(text)
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg]):
        subprocess.run(["git", "-C", repo, *c], check=True)
    return subprocess.check_output(["git", "-C", repo, "rev-parse", "--short=12", "HEAD"], text=True).strip()


def deploy_once(repo, sha=None, back=False):
    deploy.main(types.SimpleNamespace(sha=sha, back=back, list=False), root=repo)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "SMOKE", "import app")
    monkeypatch.delenv("SWARM_ROOT", raising=False)
    live = tmp_path / "routing.json"
    monkeypatch.setenv("SWARM_ROUTING", str(live))
    subprocess.run(["git", "init", "-qb", "main", tmp_path], check=True)
    (tmp_path / ".gitignore").write_text("/releases\n/current\n/queue\n"); (tmp_path / "queue").mkdir()
    return tmp_path


def test_deploy_saves_routing_snapshot(repo):
    live = repo / "routing.json"; live.write_text('{"lanes": {"a": 1}}\n')
    a = commit(repo, "V = 1\n", "a")
    deploy_once(repo, sha=a)
    snap = repo / "releases" / a
    assert (snap / "routing.snapshot.json").read_bytes() == live.read_bytes()
    digest = hashlib.sha256(live.read_bytes()).hexdigest()
    assert (snap / "routing.snapshot.sha256").read_text().split()[0] == digest
    assert deploy.current(repo) == a


def test_back_restores_an_unedited_routing_file(repo):
    live = repo / "routing.json"; live.write_text('{"v": 1}\n')
    a = commit(repo, "V = 1\n", "a"); deploy_once(repo, sha=a)
    live.write_text('{"v": 2}\n')
    b = commit(repo, "V = 2\n", "b"); deploy_once(repo, sha=b)
    assert live.read_text() == '{"v": 2}\n'
    live.chmod(0o600); deploy_once(repo, back=True)
    assert deploy.current(repo) == a and live.read_text() == '{"v": 1}\n'   # a's snapshot put back
    assert live.stat().st_mode & 0o777 == 0o600   # the restore keeps the live file's mode


@pytest.mark.parametrize("key,restored", [("lanes", False), ("new_key", True)])
def test_back_leaves_a_config_the_older_release_can_read(repo, capsys, key, restored):
    """An edit made between two deploys is in the newer snapshot too: the older one goes back only when the older code cannot read the live file."""
    (repo / "src/swarm/core").mkdir(parents=True)
    (repo / "src/swarm/core/config.py").write_text(
        "import json\ndef load(path, strict):\n    if 'new_key' in json.load(open(path)): raise SystemExit('unknown key')\n")
    live = repo / "routing.json"; live.write_text('{"lanes": 1}\n')
    a = commit(repo, "V = 1\n", "a"); deploy_once(repo, sha=a)
    edited = '{"%s": 2}\n' % key
    live.write_text(edited)
    b = commit(repo, "V = 2\n", "b"); deploy_once(repo, sha=b)
    deploy_once(repo, back=True)
    said = "".join(capsys.readouterr())
    assert deploy.current(repo) == a
    if restored:
        kept = live.with_name("routing.json.before-back")
        assert live.read_text() == '{"lanes": 1}\n' and kept.read_text() == edited and str(kept) in said
    else:
        assert live.read_text() == edited and str(repo / "releases" / a / "routing.snapshot.json") in said


def test_back_keeps_and_warns_about_an_edited_routing_file(repo, capsys):
    live = repo / "routing.json"; live.write_text('{"v": 1}\n')
    a = commit(repo, "V = 1\n", "a"); deploy_once(repo, sha=a)
    live.write_text('{"v": 2}\n')
    b = commit(repo, "V = 2\n", "b"); deploy_once(repo, sha=b)
    live.write_text('{"v": 3}\n')   # an operator edit since b was deployed
    deploy_once(repo, back=True)
    assert deploy.current(repo) == a and live.read_text() == '{"v": 3}\n'   # left exactly as edited
    err = capsys.readouterr().err
    assert "routing.json" in err and "routing.snapshot.json" in err and "edited" in err
