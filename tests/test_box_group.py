"""Grouped box runs: same-project briefs share one prepared box but finish as independent jobs."""
import os
import pathlib
import subprocess
import time

from conftest import git, lane, mkrepo
from fixtures_retry import put_brief, rows_for


def test_two_same_project_briefs_share_one_box_setup_and_both_finish(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 2})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job, offload

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "fx-one", repo, "Make one.txt containing one.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "fx-two", repo, "Make two.txt containing two.", extra="review: none\n", age=110)

    creates, uploads, boots = [], [], {"n": 0}

    def create(*a, **kw):
        creates.append("box")
        return "box-1"

    def put(did, path, data):
        data = data.read_bytes() if isinstance(data, pathlib.Path) else data
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_bytes(data)
        uploads.append(pathlib.Path(path).name)
        return True

    def drs(did, cmd, timeout=300, env=None, bg=None):
        if bg: raise AssertionError("this short test run must stay attached")
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "one.txt" in prompt: return "echo one > one.txt; echo VERDICT: land"
        if "two.txt" in prompt: return "test ! -e one.txt && echo two > two.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    real_boot = job._boot
    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", create)
    monkeypatch.setattr(agent37, "put", put)
    monkeypatch.setattr(agent37, "get", lambda did, path: pathlib.Path(path).read_bytes())
    monkeypatch.setattr(agent37, "drs", drs)
    monkeypatch.setattr(agent37, "delete", lambda did: True)
    monkeypatch.setattr(agent37, "release", lambda did: True)
    monkeypatch.setattr(agent37, "opencode_cmd", opencode_cmd)
    monkeypatch.setattr(agent37, "watch", lambda *a, **kw: None)
    monkeypatch.setattr(job, "_boot", counting_boot)
    monkeypatch.setattr(r, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(worker, "_command", lambda *a, **kw: (None, ("fail host-fallback", "-", "-")))

    task = r.take("free")
    assert task and task["id"] == "fx-one"
    r.pools.active["free"] += 1
    start = worker._launch("free", task)
    state, detail, logname = worker.run("free", task)
    worker._finish("free", task, state, detail, logname, start)

    rows = rows_for(r, "fx-one") + rows_for(r, "fx-two")
    assert state == "ok", (state, detail, rows)
    assert creates == ["box"] and boots["n"] == 1, "one box and one snapshot/setup served both briefs"
    assert (st.root / "done" / "fx-one.md").exists() and (st.root / "done" / "fx-two.md").exists()
    assert git(repo, "show", "lane/fx-one-swarm:one.txt") == "one\n"
    assert git(repo, "show", "lane/fx-two-swarm:two.txt") == "two\n"
    missing = subprocess.run(["git", "-C", str(repo), "show", "lane/fx-two-swarm:one.txt"], capture_output=True)
    assert missing.returncode != 0, "the second brief's branch does not contain the first brief's work"
    states = {c[2]: c[3] for c in rows if len(c) > 3 and c[2] in ("fx-one", "fx-two") and c[3] not in ("start", "box group")}
    assert states.get("fx-one") == "ok" and states.get("fx-two") in ("ok", "reviewed"), rows
    assert (st.root / "out" / "fx-two.free.log").exists()


def test_group_claim_respects_repo_and_privacy(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, sandbox={"group_max": 4})
    r = st.load("run")
    repo, other = mkrepo(tmp_path / "repo"), mkrepo(tmp_path / "other")
    put_brief(st.root / "queue", "same", repo, "same project")
    put_brief(st.root / "queue", "other", other, "other project")
    put_brief(st.root / "queue", "private", repo, "same project", extra="privacy: private\n")
    put_brief(st.root / "queue", "pinned-model", repo, "same project", extra="model: other/model\n")
    primary = {"id": "lead", "cwd": str(repo), "brief": "lead", "opts": {}}

    got = r.group_claim("free", primary, most=4)

    assert [t["id"] for t in got] == ["same"]
    assert (st.root / "taken" / "same.md").exists()
    assert (st.root / "queue" / "other.md").exists() and (st.root / "queue" / "private.md").exists()
    assert (st.root / "queue" / "pinned-model.md").exists()


def test_group_claim_skips_overlapping_write_sets(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()}, sandbox={"group_max": 4})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "overlap", repo, "Edit same.txt with one change.")
    put_brief(st.root / "queue", "separate", repo, "Edit other.txt with one change.")
    primary = {"id": "lead", "cwd": str(repo), "brief": "Edit same.txt in the lead job.", "opts": {}}

    got = r.group_claim("free", primary, most=4)

    assert [t["id"] for t in got] == ["separate"]
    assert (st.root / "queue" / "overlap.md").exists()
