#!/usr/bin/env python3
"""box/jobparity.sh: --compare same differs; a denied repo or missing deny list refuses (exit 2)."""
import json
import pathlib
import subprocess
import tempfile

BOX = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "box"


def run_compare(host, box):
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "h").write_text(host)
        (d / "b").write_text(box)
        return subprocess.run([str(BOX / "jobparity.sh"), "--compare", str(d / "h"), str(d / "b")],
                              env={"PATH": "/usr/bin:/bin"}, capture_output=True).returncode


def test_compare_same_and_different():
    h = "repo tests\t0\t12\t0\t1.50\n"
    assert run_compare(h, h) == 0
    assert run_compare(h, "repo tests\t1\t11\t1\t2.00\n") == 1
    assert run_compare(h, "repo tests\t0\t11\t0\t2.00\n") == 1
    assert run_compare(h, "other\t0\t12\t0\t2.00\n") == 1


def run_refusal(routing_text, path=True):
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        env = {"PATH": "/usr/bin:/bin"}
        repo = d / "swarm" / "repo"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=t@example.org",
                        "commit", "-qm", "fixture", "--allow-empty"], check=True)
        # The missing second path stops before any remote lease even if the deny check regresses.
        (d / "types").write_text(f"repo tests | {repo} | true\nstop | {d}/missing | false\n")
        env["JOBTYPES"] = str(d / "types")
        if path:
            cfg = d / "routing.json"
            cfg.write_text(routing_text)
            env["SWARM_ROUTING"] = str(cfg)
        else:
            env["SWARM_ROUTING"] = str(d / "missing-routing.json")
        r = subprocess.run([str(BOX / "jobparity.sh")], env=env, capture_output=True)
        if routing_text and json.loads(routing_text)["sandbox"]["ssh"].get("deny"):
            assert b"repo matches sandbox.ssh.deny (swarm)" in r.stderr
        else:
            assert b"routing deny list missing or unreadable" in r.stderr
        return r.returncode


def test_deny_refusal_and_missing_list():
    deny = json.dumps({"sandbox": {"ssh": {"deny": ["swarm"]}}})
    assert run_refusal(deny) == 2
    assert run_refusal("", path=False) == 2
    assert run_refusal(json.dumps({"sandbox": {"ssh": {}}})) == 2
    assert run_refusal(json.dumps({"sandbox": {"ssh": {"deny": []}}})) == 2


def test_the_documented_config_path_is_read():
    """The config lives in ~/.config/swarm; a path built in the script missed it and refused to run."""
    with tempfile.TemporaryDirectory() as d:
        home = pathlib.Path(d)
        (home / ".config" / "swarm").mkdir(parents=True)
        (home / ".config" / "swarm" / "routing.json").write_text(json.dumps({"sandbox": {"ssh": {"deny": ["swarm"]}}}))
        (home / "types").write_text(f"stop | {d}/missing | false\n")   # stops before any lease
        r = subprocess.run([str(BOX / "jobparity.sh")], env={"PATH": "/usr/bin:/bin", "HOME": d, "JOBTYPES": str(home / "types")}, capture_output=True)
        assert b"deny list missing" not in r.stderr


if __name__ == "__main__":
    import tmpiso; tmpiso.isolate()
    test_compare_same_and_different()
    test_deny_refusal_and_missing_list()
    print("ok")
