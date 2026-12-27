"""The step that strips keys from the environment of a landing check: run.check_env() runs a brief's
`check:` (the gate that lands it) with the host environment but without the swarm-only keys."""
from swarm.app import runner
run = runner()


def test_check_env_strips_swarm_only_keys_and_keeps_the_rest(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    for k in ("SWARM_ROOT", "SWARM_ROUTING", "CRSS_SESSION", "AGENT37_API_KEY", "OPENCODE_API_KEY",
              "AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"):
        monkeypatch.setenv(k, "x")
    env = run.check_env()
    assert not {"SWARM_ROOT", "SWARM_ROUTING", "CRSS_SESSION", "AGENT37_API_KEY", "OPENCODE_API_KEY",
                "AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"} & set(env)
    assert env.get("PATH") == "/usr/bin:/bin"   # a key the check needs is kept


def test_run_check_runs_the_check_in_its_own_temp_dir(tmp_path):
    """The check subprocess gets a short-lived swarm-check-* TMPDIR/TEMP/TMP, gone when it ends."""
    where = tmp_path / "where"; where.mkdir()
    rc, text = run.run_check('echo "$TMPDIR|$TEMP|$TMP"', str(where), {})
    assert rc == 0
    d = text.strip().split("|")[0]
    assert d and d == text.strip().split("|")[1] == text.strip().split("|")[2]
    import os
    assert os.path.basename(d).startswith("swarm-check-")
    assert not os.path.exists(d)
