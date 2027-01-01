"""SSH login leases against a disposable jobctl filesystem and fake SSH transport."""
import json
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from conftest import git, lane, mkrepo
from swarm.app import tools


@pytest.fixture
def box(tmp_path):
    helper = Path(__file__).parents[1] / "examples/ssh-server/jobctl"
    conf = tmp_path / "jobctl.conf"
    conf.write_text(r'''
JOB_USERS="job1 job2"
STATE=$PWD/state
MIRROR=$PWD/mirror
for f in nft loginctl pkill mountpoint chown ipcs crontab; do eval "$f() { :; }"; done
pgrep() { return 1; }
timeout() { shift 3; "$@"; }
setpriv() { echo "${1#--reuid=}" >> "$USERS_LOG"; shift 3; "$@"; }
find() { [[ $1 == "$PWD"/jobs/* ]] && command find "$@"; }
devin() { echo "${STATUS:-Logged in as test}"; }
codex() { echo "fake account"; return "${RC:-0}"; }
claude() { echo "{\"loggedIn\": ${CLAUDE_IN:-true}}"; }
grok() { echo "${GROK_STATUS:-You are logged in with test}"; }
''')
    script = helper.read_text().replace("/etc/jobctl.conf", str(conf))
    for path in ("/jobs", "/home/$admin_user"):
        script = script.replace(path, str(tmp_path) + path)
    for u in ("job1", "job2"):
        for d in ("home", f"tmp-inst/{u}", f"vartmp-inst/{u}"):
            (tmp_path / "jobs" / u / d).mkdir(parents=True)
    admin = tmp_path / "home" / "swarm"
    for path in (".codex/auth.json", ".local/share/devin/credentials.toml", ".claude/.credentials.json", ".grok/auth.json", ".grok/auth-xai-subscription-token.json"):
        (admin / path).parent.mkdir(parents=True, exist_ok=True)
        (admin / path).write_text("fixture")
    hamster = admin / "secrets/hamster"
    hamster.mkdir(parents=True)
    for name in ("instance.json", "token.json"):
        (hamster / name).write_text(json.dumps({"access_token": "fixture"}))
    (hamster / "auth.py").write_text("fixture")

    def call(*args, rc=0, **env):
        env = {"USERS_LOG": str(tmp_path / "users"), "ADMIN_HOME": str(tmp_path / "home" / "swarm"), **env}
        r = subprocess.run(["bash", "-s", "--", *args], input=script, cwd=tmp_path,
                           env=env, text=True, capture_output=True, timeout=5)
        assert r.returncode == rc and not r.stderr, r.stderr
        assert r.stdout.strip() in (["job1", "job2"] if args[0] == "acquire" and not rc else [""])
        return r.stdout.strip()
    return call


def test_status_is_silent_and_rejects_signed_out_even_on_zero_exit(box):
    box("signed-in", "devin", rc=1)   # Devin stays on the host: no sign-in transfer to boxes
    box("signed-in", "codex", RC="1", rc=1)
    box("signed-in", "codex")
    box("signed-in", "claude", CLAUDE_IN="false", rc=1)
    box("signed-in", "claude")
    box("signed-in", "grok", GROK_STATUS="You are not authenticated.", rc=1)
    box("signed-in", "grok")
    box("acquire", "swarm", "60", "aa", "-", "../bad", rc=2)


def test_hamster_sign_in_needs_both_token_files(box, tmp_path):
    box("signed-in", "hamster")
    token = tmp_path / "home/swarm/secrets/hamster/token.json"
    away = token.with_suffix(".json.away")
    token.rename(away)
    box("signed-in", "hamster", rc=1)
    away.rename(token)
    box("signed-in", "hamster")


def test_release_refreshes_once_and_wipes_before_reuse(box, tmp_path):
    home = tmp_path / "jobs/job1/home"
    auth = home / ".codex/auth.json"
    other = home / ".local/share/devin/credentials.toml"
    assert box("acquire", "swarm", "60", "aa", "-", "codex") == "job1"
    assert auth.read_text() == "fixture" and not other.exists()
    assert auth.stat().st_mode & 0o777 == 0o600
    box("release", "job1", "bb")
    assert auth.exists()
    assert box("acquire", "swarm", "60", "bb", "-", "codex") == "job2"
    auth.write_text("refreshed")
    box("release", "job1", "aa")
    assert not list(home.iterdir())
    (tmp_path / "jobs" / "job2" / "home" / ".codex" / "auth.json").write_text("stale")
    box("release", "job2", "bb")
    assert (tmp_path / "home" / "swarm" / ".codex/auth.json").read_text() == "refreshed"
    box("acquire", "swarm", "0", "cc", "mirror", "devin", rc=2)   # Devin sign-in is never copied to a box
    assert not other.exists()
    box("reap")
    assert (tmp_path / "home" / "swarm" / ".local/share/devin/credentials.toml").read_text() == "fixture"
    box("wipe", "job1")
    box("acquire", "swarm", "60", "dd")
    assert not list(home.iterdir())
    assert set((tmp_path / "users").read_text().split()) == {"swarm", "job1", "job2"}   # the configured admin, no fixed login


def test_probe_caches_both_results_per_tool(swarm_stack, monkeypatch):
    ssh = swarm_stack({"x": lane()}).load("run").sandbox_ssh
    calls = []
    def probe(argv, **kwargs):
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        calls.append(argv[-1])
        return subprocess.CompletedProcess(argv, int(argv[-1] != "codex"))
    monkeypatch.setattr(ssh, "host", lambda: "fake")
    monkeypatch.setattr(ssh, "_logins", {})
    monkeypatch.setattr(ssh, "_signin_read", {})
    monkeypatch.setattr(subprocess, "run", probe)
    import time
    assert ssh.signed_in("codex") and not ssh.signed_in("devin")   # Devin is host-only: never probed on a box
    ssh.signed_in("grok")   # a never-read grok answer does not pin to host
    for _ in range(100):
        if all(until != float("inf") for until, _ in ssh._logins.values()): break
        time.sleep(0.01)
    for _ in range(2):
        assert ssh.signed_in("codex") and not ssh.signed_in("devin")
        assert not ssh.signed_in("grok")
    assert sorted(calls) == ["codex", "grok"]


def test_unread_or_expired_sign_in_does_not_pin_to_host(swarm_stack, monkeypatch):
    r = swarm_stack({"cli": lane(tool="codex", model="full", light_model="light", trailer_by_model={"full": "Full"})}).load("run")
    ssh = r.sandbox_ssh
    import time
    def wait():
        for _ in range(100):
            if all(until != float("inf") for until, _ in ssh._logins.values()): break
            time.sleep(0.01)
    monkeypatch.setattr(ssh, "host", lambda: "fake")
    monkeypatch.setattr(ssh, "_logins", {})
    monkeypatch.setattr(ssh, "_signin_read", {})
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1))
    assert r.box_block_reason("cli") == ""
    wait()
    assert r.box_block_reason("cli") == "lane cannot run on box: codex CLI needs sign-in"
    for k, (_, v) in list(ssh._logins.items()): ssh._logins[k] = (0, v)
    assert r.box_block_reason("cli") == "lane cannot run on box: codex CLI needs sign-in"   # stays blocked while re-read
    wait()
    assert r.box_block_reason("cli") == "lane cannot run on box: codex CLI needs sign-in"


@pytest.mark.parametrize("tool", ["codex", "claude", "grok"])
def test_cli_offload_uses_only_ssh_and_host_argv(tool, swarm_stack, tmp_path, monkeypatch):
    cfg = lane(tool=tool, model="full", light_model="light", trailer_by_model={"full": "Full"})
    st = swarm_stack({"cli": cfg})
    r, boxes = map(st.load, ("run", "swarm.boxes.offload"))
    ssh = r.sandbox_ssh
    repo = str(mkrepo(tmp_path / "repo"))
    tree = repo, repo, "lane/test-swarm", r.git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(ssh, "signed_in", lambda _: False)
    assert r.box_block_reason("cli") == f"lane cannot run on box: {tool} CLI needs sign-in"
    monkeypatch.setattr(ssh, "signed_in", lambda name: name == tool)
    monkeypatch.setattr(ssh, "host", lambda: "fake")
    monkeypatch.setattr(ssh, "available", lambda: True)
    monkeypatch.setattr(boxes.mirror, "manifest", lambda _: {})
    monkeypatch.setattr(r, "brief_private", lambda *a: False)
    monkeypatch.setattr(r.claim, "brief_private", lambda *a: False)
    monkeypatch.setattr(r, "api_key", lambda: "fake-scrub-key")  # local result scrubber
    monkeypatch.setattr(r.pools, "api_key", lambda: "fake-scrub-key")  # local result scrubber
    monkeypatch.setattr(ssh, "put", lambda *a: pytest.fail("host key uploaded"))
    monkeypatch.setattr(boxes.job, "prepare", lambda *a, **kw: None)
    monkeypatch.setattr(r, "receipt", lambda *a: "done")
    monkeypatch.setattr(r._execute, "receipt", lambda *a: "done")
    calls = []
    def ctl(*args):
        calls.append(args)
        return "job1"
    monkeypatch.setattr(ssh, "_jobctl", ctl)
    commands = []
    def run_job(did, tid, path, cmd, *args, **kw):
        assert kw["backend"] is ssh and kw["env"] is None
        kw["before_run"]()
        commands.append(shlex.split(cmd))
        return 0, "VERDICT PASS", b"", b""
    monkeypatch.setattr(boxes.job, "run_job", run_job)
    task = dict(id="rv-test", cwd=repo, brief="Check 'quoted' $(example)", opts={}, box_only=True)
    assert r.box_block_reason("cli") == "" and boxes.box_guards("cli")
    assert r.offload("cli", task, tree, task["brief"], 60)[0] == "ok"
    assert calls[0][-2:] == ("mirror", tool) and calls[1] == ("release", "job1", calls[0][3])
    argv, = commands
    prompt = next(a for a in argv if task["brief"] in a)
    adapter = tools.of(tool)
    assert argv == [tool, *adapter.command(tools.Job(adapter, cfg, prompt, cwd=repo, review=True, on_box=True))[1:]]



def test_grok_login_copies_auth_and_optional_token_and_keeps_refresh_writeback_to_auth(box, tmp_path):
    admin = tmp_path.joinpath("home", "swarm", ".grok")
    home = tmp_path.joinpath("jobs", "job1", "home", ".grok")
    assert box("acquire", "swarm", "60", "aa", "-", "grok") == "job1"
    for name in ("auth.json", "auth-xai-subscription-token.json"):
        assert (home / name).read_text() == "fixture"
        assert (home / name).stat().st_mode & 0o777 == 0o600
    (home / "auth.json").write_text("refreshed")
    (home / "auth-xai-subscription-token.json").write_text("short-lived")
    box("release", "job1", "aa")
    assert (admin / "auth.json").read_text() == "refreshed"
    assert (admin / "auth-xai-subscription-token.json").read_text() == "fixture"
    assert not home.exists()
    token = admin / "auth-xai-subscription-token.json"
    token.unlink()
    assert box("acquire", "swarm", "60", "bb", "-", "grok") == "job1"
    assert (home / "auth.json").read_text() == "refreshed" and not (home / "auth-xai-subscription-token.json").exists()
    (home / "auth.json").write_text("stale")
    box("release", "job1", "bb", GROK_STATUS="You are not authenticated.")
    assert (admin / "auth.json").read_text() == "refreshed"

def test_hamster_login_copy_skips_refresh_code_and_never_writes_back(box, tmp_path):
    admin = tmp_path.joinpath("home", "swarm", "secrets", "hamster")
    home = tmp_path.joinpath("jobs", "job1", "home", "secrets", "hamster")
    assert box("acquire", "swarm", "60", "aa", "-", "hamster") == "job1"
    for name in ("instance.json", "token.json"):
        assert json.loads((home / name).read_text())["access_token"] == "fixture"
        assert (home / name).stat().st_mode & 0o777 == 0o600
    assert not (home / "auth.py").exists()
    before = (admin / "instance.json").read_text(), (admin / "token.json").read_text()
    (home / "instance.json").write_text(json.dumps({"access_token": "changed-in-job"}))
    (home / "token.json").write_text(json.dumps({"access_token": "changed-in-job"}))
    box("release", "job1", "aa")
    assert ((admin / "instance.json").read_text(), (admin / "token.json").read_text()) == before
    assert not home.exists()


def _hamster_box_run(swarm_stack, tmp_path, monkeypatch, task, patch=b"", tree=None, **lane_kw):
    cfg = lane(tool="hamster", model="h/m", gateway="h", cap=1, floor_usd=0.25, **lane_kw)
    st = swarm_stack({"hamster": cfg})
    r, boxes = map(st.load, ("run", "swarm.boxes.offload"))
    ssh = r.sandbox_ssh
    monkeypatch.setattr(ssh, "signed_in", lambda _: False)
    assert r.box_block_reason("hamster") == "lane cannot run on box: hamster CLI needs sign-in"
    monkeypatch.setattr(ssh, "signed_in", lambda name: name == "hamster")
    monkeypatch.setattr(ssh, "host", lambda: "fake")
    monkeypatch.setattr(ssh, "available", lambda: True)
    monkeypatch.setattr(boxes.mirror, "manifest", lambda _: {})
    monkeypatch.setattr(r, "brief_private", lambda *a: False)
    monkeypatch.setattr(r.claim, "brief_private", lambda *a: False)
    monkeypatch.setattr(r, "api_key", lambda: "fake-scrub-key")
    monkeypatch.setattr(r.pools, "api_key", lambda: "fake-scrub-key")
    monkeypatch.setattr(boxes.job, "prepare", lambda *a, **kw: None)
    monkeypatch.setattr(r, "receipt", lambda *a: "done")
    monkeypatch.setattr(r._execute, "receipt", lambda *a: "done")
    calls = []
    monkeypatch.setattr(ssh, "_jobctl", lambda *args: calls.append(args) or "job1")
    uploads = []
    monkeypatch.setattr(ssh, "put", lambda did, path, data: uploads.append((str(path), str(data))) or True)
    commands, run_kwargs = [], []
    def run_job(did, tid, path, cmd, *args, **kw):
        assert kw["backend"] is ssh
        run_kwargs.append(kw)
        kw["before_run"]()
        commands.append(shlex.split(cmd))
        return 0, "hamster: wall=1s spent=$0.0100 balance=$1.9900 model=h/m tokens~est=10\nVERDICT PASS", patch, b""
    monkeypatch.setattr(boxes.job, "run_job", run_job)
    tree = tree or (task["cwd"], task["cwd"], "lane/test-swarm", r.git(task["cwd"], "rev-parse", "HEAD"))
    assert r.box_block_reason("hamster") == "" and boxes.box_guards("hamster")
    result = r.offload("hamster", task, tree, task["brief"], 60)
    assert result and result[0] == "ok", (result, task.get("host_reason"), calls, commands)
    return r, cfg, calls, uploads, commands, run_kwargs


def test_hamster_review_offload_ships_diff_runtime_routing_and_login(swarm_stack, tmp_path, monkeypatch):
    repo = str(mkrepo(tmp_path / "repo"))
    base = git(repo, "rev-parse", "HEAD").strip()
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", str(wt), "-b", "lane/test-swarm")
    (wt / "a.txt").write_text("changed\n")
    git(wt, "commit", "-qam", "change")
    brief = f"Independent review of commits {base[:10]}..HEAD in this repo.\n"
    task = dict(id="rv-ham", cwd=repo, brief=brief, opts={}, box_only=True)
    tree = (repo, str(wt), "lane/test-swarm", base)
    r, cfg, calls, uploads, commands, run_kwargs = _hamster_box_run(swarm_stack, tmp_path, monkeypatch, task, tree=tree)
    assert calls[0][-2:] == ("mirror", "hamster")
    assert calls[1] == ("release", "job1", calls[0][3])
    argv, = commands
    assert argv[:4] == ["python3", "/tmp/swarm-hamster.py", "--limit", "0"]
    assert "--edit" not in argv and "--sandbox" not in argv
    assert "no checkout" in argv[-1] and "\n\nDIFF:\n" in argv[-1] and "diff --git" in argv[-1]
    uploaded, source = uploads[0]
    assert uploaded == "/tmp/swarm-hamster.py" and source.endswith("src/swarm/boxes/hamster.py")
    routing = json.loads(run_kwargs[0]["routing_cfg"])
    assert routing["lanes"]["hamster"]["floor_usd"] == cfg["floor_usd"]
    assert routing["site"]["hamster_secrets"] == "~/secrets/hamster"
    assert set(routing["site"]) == {"hamster_secrets", "hamster_instance", "hamster_org"}
    assert str(tmp_path) not in json.dumps(routing)
    assert "hamster: wall=1s spent=$0.0100 balance=$1.9900 model=h/m" in (r.OUT / "rv-ham.hamster.log").read_text()


def test_hamster_edit_offload_uses_edit_mode_on_the_box(swarm_stack, tmp_path, monkeypatch):
    repo = str(mkrepo(tmp_path / "repo"))
    (tmp_path / "repo" / "a.txt").write_text("done\n")
    patch = subprocess.run(["git", "-C", repo, "diff"], capture_output=True, check=True).stdout
    git(repo, "checkout", "-q", "--", "a.txt")
    brief = "Edit a.txt to say done.\n"
    task = dict(id="fix-ham", cwd=repo, brief=brief, opts={"edit": True}, box_only=True)
    _r, _cfg, calls, uploads, commands, run_kwargs = _hamster_box_run(swarm_stack, tmp_path, monkeypatch, task, patch=patch)
    argv, = commands
    assert argv[:4] == ["python3", "/tmp/swarm-hamster.py", "--limit", "0"]
    assert "--edit" in argv and "--sandbox" not in argv
    assert calls[0][-2:] == ("mirror", "hamster") and uploads[0][0] == "/tmp/swarm-hamster.py"


def test_devin_lane_is_host_only_and_never_asks_a_box_for_sign_in(swarm_stack, monkeypatch):
    r = swarm_stack({"dev": lane(tool="devin", model="swe-2-1-max", gateway="devin", cap=1)}).load("run")
    ssh = r.sandbox_ssh
    monkeypatch.setattr(ssh, "signed_in", lambda name: pytest.fail("devin must not probe a box sign-in"))
    assert r.box_block_reason("dev") == "lane runs on the host only: devin CLI stays on this host"
    assert not r.box_guards("dev")
