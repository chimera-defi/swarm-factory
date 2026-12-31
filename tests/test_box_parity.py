#!/usr/bin/env python3
"""box/parity.sh --compare: a version mismatch or a missing tool fails, a warn row does not."""
import hashlib
import json
import pathlib
import shutil
import subprocess
import tempfile

import pytest

BOX = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "box"


def run(host, box):
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "m").write_text("# c\na|1.0|apt|a|a --version\nc|2.0|warn|-|c --version\ns|-|absent|why|-\n")
        (d / "h").write_text(host)
        (d / "b").write_text(box)
        return subprocess.run([str(BOX / "parity.sh"), "--compare", str(d / "h"), str(d / "b")],
                              env={"MANIFEST": str(d / "m"), "PATH": "/usr/bin:/bin"}, capture_output=True).returncode


def test_parity_exit_codes():
    assert run("a\t1.0\nc\t2.0\n", "a\t1.0\nc\t3.0\n") == 0
    assert run("a\t1.0\nc\t2.0\n", "a\t1.1\nc\t2.0\n") == 1
    assert run("a\t1.0\nc\t2.0\n", "c\t2.0\n") == 1
    assert run("a\tmissing\nc\t2.0\n", "a\tmissing\nc\t2.0\n") == 1


def _fake_box(tmp_path, manifest):
    """A config with a documentation address, and an ssh and rsync that act on this machine; only the pool "second" has a free user."""
    fake = tmp_path / "bin"; fake.mkdir()
    (fake / "ssh").write_text('#!/bin/bash\necho "$*" >> "$LOG"\ncase "${@: -1}" in *"acquire second"*) echo job1 ;; *acquire*) exit 3 ;; "bash -s") exec bash -s ;; esac\n')
    (fake / "rsync").write_text('#!/bin/bash\ncp -r "${@: -2:1}" "$SENT"\n')
    (fake / "mytool").write_text("#!/bin/bash\necho mytool 1.2.3\n")
    for f in fake.iterdir(): f.chmod(0o755)
    (tmp_path / "tools").write_text(manifest)
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": {}, "sandbox": {"ssh": {
        "host": "192.0.2.10", "admin": "boss", "pools": ["first", "second"], "tools": str(tmp_path / "tools")}}}))
    return {"PATH": f"{fake}:/usr/bin:/bin", "HOME": str(tmp_path), "SWARM_ROUTING": str(tmp_path / "routing.json"),
            "SWARM_ROOT": str(tmp_path), "LOG": str(tmp_path / "log"), "SENT": str(tmp_path / "sent")}


def test_the_scripts_take_the_box_from_the_swarm_config(tmp_path):
    env = _fake_box(tmp_path, "mytool|-|copy|-|mytool --version\n")
    r = subprocess.run([str(BOX / "push.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "mytool" in r.stdout and "1.2.3" in r.stdout, r.stdout + r.stderr
    sent = (tmp_path / "sent" / "tools.manifest").read_text().split("|")
    assert sent[1] == "1.2.3" and len(sent[3]) == 64, "version and sha256 come from this host"
    log = (tmp_path / "log").read_text()
    assert "boss@192.0.2.10" in log and "acquire first 10800 " in log and "jobctl release job1" in log


def test_lease_uses_the_configured_window_not_a_hardcoded_900(tmp_path):
    env = _fake_box(tmp_path, "mytool|-|copy|-|mytool --version\n")
    cfg = json.loads((tmp_path / "routing.json").read_text())
    cfg["sandbox"]["ssh"]["lease_s"] = 7500
    (tmp_path / "routing.json").write_text(json.dumps(cfg))
    r = subprocess.run([str(BOX / "push.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "acquire first 7500 " in (tmp_path / "log").read_text()


@pytest.mark.parametrize("bad", ["0", "-1", "bad", "7500 extra", "7500;id"])
def test_lease_rejects_a_value_the_remote_shell_could_reparse(tmp_path, bad):
    env = _fake_box(tmp_path, "")
    env["LEASE_S"] = bad
    box = tmp_path / "box"
    shutil.copytree(BOX, box)
    (box / "box.env").write_text("BOX=fake; ADMIN=boss; SSH=(ssh); POOLS=(second)\n")
    r = subprocess.run(["bash", "-ec", 'here=$1; . "$here/env.sh"; box_env; lease', "_", str(box)],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "invalid lease seconds" in r.stderr, r.stdout + r.stderr
    assert not (tmp_path / "log").exists()


def test_copy_url(tmp_path):
    source = tmp_path / "download"
    source.write_bytes(b"verified tool")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    row = f"mytool|-|copy|{digest}|mytool --version | cat|{source.as_uri()}\n"
    env = _fake_box(tmp_path, row)
    subprocess.run([BOX / "push.sh"], env=env, check=True)
    sent = tmp_path / "sent"
    manifest = sent / "tools.manifest"
    assert manifest.read_text() == row.replace("|-|", "|1.2.3|")
    (sent / "stage").rmdir()

    # Run only the copy loop with local destinations. The other steps change the host.
    script = (sent / "install_tools.sh").read_text()
    helpers = script[script.index("rows()"):script.index("mapfile")]
    loop = script[script.index("while IFS="):script.index("done < <(rows copy)")] + "done < <(rows copy)"
    loop = loop.replace("/opt/boxtools", "$PWD/tools").replace("/usr/local/bin", "bin")
    (sent / "bin").mkdir()

    def install():
        return subprocess.run(["bash", "-euc", helpers + loop], cwd=sent).returncode

    link = sent / "bin/mytool"
    binary = sent / "tools/mytool-1.2.3/mytool"
    source.write_bytes(b"wrong")
    assert install() != 0 and not binary.exists() and not link.is_symlink()
    source.write_bytes(b"verified tool")
    assert install() == 0 and link.samefile(binary) and link.read_bytes() == source.read_bytes()
    binary.unlink()
    (sent / "stage").mkdir()
    staged = sent / "stage/mytool"
    staged.write_bytes(b"wrong")
    assert install() != 0 and not binary.exists()
    staged.write_bytes(source.read_bytes())
    manifest.write_text(manifest.read_text().removesuffix(f"|{source.as_uri()}\n") + "\n")
    assert install() == 0 and binary.read_bytes() == staged.read_bytes()


def test_without_a_server_the_scripts_say_what_to_set(tmp_path):
    env = _fake_box(tmp_path, "")
    (tmp_path / "routing.json").write_text('{"lanes": {}}')
    r = subprocess.run([str(BOX / "parity.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "sandbox.ssh.host" in r.stderr


if __name__ == "__main__":
    import tmpiso; tmpiso.isolate()
    test_parity_exit_codes()
    print("ok")
