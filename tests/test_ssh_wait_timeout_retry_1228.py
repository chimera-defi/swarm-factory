"""An SSH box run that hits the detached wait timeout after starting retries on a fresh box, not straight on the host."""
from conftest import git, lane, mkrepo


def test_a_started_ssh_wait_timeout_retries_fresh_not_the_host(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane()})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(r, "paused", {})
    monkeypatch.setattr(r, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_a37, "opencode_cmd", lambda *a, **k: "cmd")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    r.BOX_FAILS.clear()
    head = git(repo, "rev-parse", "HEAD")
    tree = (str(repo), str(repo), "lane/x-swarm", head)
    calls = []

    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh)
        if not fresh:
            task["_box_started"] = True
            raise RuntimeError("ssh box wait timed out")
        log.write_text("sandbox agent37 box rc=0\nThere are 4 boxes available.\n")
        return "ok", "kept", log.name

    from swarm.boxes import offload
    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(offload, "sandbox_once", once)
    task = {"id": "sshwait-1", "cwd": tree[0], "brief": "Survey the box pool and report the count.\n", "opts": {}}
    try:
        got = r.offload("free", task, tree, task["brief"], 60)
        assert got and got[0] == "ok" and calls == [False, True], (got, calls)
    finally:
        r.BOX_FAILS.clear()
