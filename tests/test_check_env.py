"""The step that strips keys from the environment of a landing check: run.check_env() runs a brief's
`check:` (the gate that lands it) with the host environment but without the swarm-only keys."""
import run


def test_check_env_strips_swarm_only_keys_and_keeps_the_rest(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    for k in ("SWARM_ROOT", "SWARM_ROUTING", "CRSS_SESSION", "AGENT37_API_KEY", "OPENCODE_API_KEY",
              "AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"):
        monkeypatch.setenv(k, "x")
    env = run.check_env()
    assert not {"SWARM_ROOT", "SWARM_ROUTING", "CRSS_SESSION", "AGENT37_API_KEY", "OPENCODE_API_KEY",
                "AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"} & set(env)
    assert env.get("PATH") == "/usr/bin:/bin"   # a key the check needs is kept
