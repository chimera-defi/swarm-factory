"""A branch of a scanned repo does not land with a private value in its added lines, and the refusal never repeats the value."""
import json, time

from conftest import git, lane, mkrepo, point_root
from fixtures_land import LANE, add_worktree, land_cfg, make_branch, ready, train_state

plain = lambda text: text.replace("|", "")   # the bar keeps this file itself clean
OUTSIDE = ".".join(map(str, (8, 8, 4, 4)))   # routable, nobody's private server
KEY = "our_box" + "_key"   # joined here, so the check of the public export does not take this file for a leak
CONFIG = {"sandbox": {"ssh": {"host": "builder@192.0.2.7", "key": "~/.ssh/" + KEY}}, "site": {"launcher": "night-desk-7", "supply_words": ["feature"]}}


def _train(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    from swarm.core import config
    from swarm.core.landing import train as M
    point_root(st.root, M)
    cfg = json.loads(config.active_path().read_text())
    cfg["repos"]["private"] = ["~/code/secret-shop"]
    config.active_path().write_text(json.dumps(cfg | CONFIG))
    return M, st.root, mkrepo(tmp_path / "repo"), config


def _land(M, root, repo, tid, edits, **cfg):
    make_branch(repo, tid, edits); add_worktree(root, repo, tid); ready(root, tid)
    (root / "out" / f"rv2-{tid}.{LANE}.log").write_text("VERDICT: land\n")   # both reviewers passed it
    out = M.run_tick(root=root, cfg=land_cfg(repo) | {"scan_repos": ["repo"]} | cfg, now=time.time())
    return train_state(root, f"lane/{tid}-swarm"), out


def test_each_kind_of_private_value_stops_the_landing_unnamed(swarm_stack, tmp_path):
    M, root, repo, _ = _train(swarm_stack, tmp_path)
    leaked = {"server address": OUTSIDE, "login": "me@" + OUTSIDE, "key file name": plain("~/.ss|h/my_own_key"), "private value (repos.private)": "secret-shop",
              "private config value": "/home/" + "builder", "private key": "-----BEGIN " + "PRIVATE KEY-----\n" + "MIIB" * 8}
    leaked_config = {"server address": "192.0.2.7", "key file name": KEY}   # known only from the config
    cases = [*leaked.items(), *leaked_config.items()]
    for i, (kind, value) in enumerate(cases):
        st, out = _land(M, root, repo, f"x{i}", [(f"f{i}.py", f"ok = 1\nx = {value}\n")])
        assert st["state"] == "leak" and f"{kind} in f{i}.py:2" in st["note"], (kind, st)
        assert value not in json.dumps(st) + out, kind
        assert not (repo / f"f{i}.py").exists()
    for name, text in (("night-desk-7.txt", "feature\n"), ("night-desk-7.bin", "\0\1"), ("night-desk-7.none", "")):   # text, binary, empty
        st, out = _land(M, root, repo, "n" + name[-3:], [(name, text)])
        assert st["state"] == "leak" and "private value (site.launcher) in the name of a file" in st["note"] and "night-desk-7" not in st["note"], st
    wide = OUTSIDE.encode("utf-16-le").decode() + "\n\0"
    assert _land(M, root, repo, "wide", [("pic.bin", "\0\1\n" + wide)])[0]["state"] == "leak"


def test_a_carriage_return_in_a_file_neither_stops_the_scan_nor_hides_a_value(tmp_path):
    from swarm.core.landing import leaks
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\r\r\n" + f"a\rx = {OUTSIDE}\n".encode())
    (repo / "after.txt").write_text(f"x = {OUTSIDE}\n")
    git(repo, "add", "."); git(repo, "commit", "-qm", "pic")
    assert leaks.found(repo, base, "HEAD", cfg={}) == ["server address in after.txt:1", "server address in pic.png:4"]


def test_the_scan_lets_ordinary_work_and_other_repos_land(swarm_stack, tmp_path):
    M, root, repo, config = _train(swarm_stack, tmp_path)
    (repo / "old.txt").write_text(f"was here: {OUTSIDE}\n"); git(repo, "add", "old.txt"); git(repo, "commit", "-qm", "old")
    fine = "a builder, ssh me@192.0.2.9; ssh -T git@github.com; ssh you@box.example.com; feature 1.2.3; ~/.ssh/id_ed25519\n"
    assert _land(M, root, repo, "fine", [("docs.txt", fine), ("old.txt", "gone\n")])[0]["state"] == "merged"
    assert _land(M, root, repo, "note", [("notes/a.md", "asked night-desk-7\n")], scan_private_files=["notes/*"])[0]["state"] == "merged"
    assert _land(M, root, repo, "note2", [("notes/b.md", f"asked {OUTSIDE}\n")], scan_private_files=["notes/*"])[0]["state"] == "leak"
    assert _land(M, root, repo, "other", [("o.txt", OUTSIDE + "\n")], scan_repos=["elsewhere"])[0]["state"] == "merged"


def test_without_a_readable_config_the_looks_are_still_checked_and_nothing_else_waits(swarm_stack, tmp_path, monkeypatch):
    M, root, repo, config = _train(swarm_stack, tmp_path)
    from swarm.core.landing import leaks
    monkeypatch.setattr(leaks.config, "_parsed", lambda p: {"site": "broken"})
    assert _land(M, root, repo, "ok", [("a.txt", "night-desk-7\n")])[0]["state"] == "merged"
    assert _land(M, root, repo, "bad", [("b.txt", OUTSIDE + "\n")])[0]["state"] == "leak"
