#!/usr/bin/env python3
"""box/parity.sh --compare: a version mismatch or a missing tool fails, a warn row does not."""
import pathlib
import subprocess
import tempfile

BOX = pathlib.Path(__file__).resolve().parent / "box"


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


if __name__ == "__main__":
    test_parity_exit_codes()
    print("ok")
