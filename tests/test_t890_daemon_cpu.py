"""The runner's per-tick scan: an unchanged routing file is not re-parsed, and a brief added or a job ended
is still seen on the next tick (t890 daemon CPU)."""
import json
import os
import time

from conftest import lane, mkrepo, write_routing


def test_routing_config_is_parsed_once_per_stat_and_refreshed_on_edit(tmp_path, monkeypatch):
    from swarm.core import config
    p = write_routing(tmp_path / "routing.json", {"any": lane()}, site={"fallback": "desk-a", "launcher": "l1"})
    monkeypatch.setenv("SWARM_ROUTING", str(p))
    config._CFG_CACHE.clear()
    assert config.site("fallback") == "desk-a"
    conf = json.loads(p.read_text()); conf["site"]["fallback"] = "desk-bb"
    p.write_text(json.dumps(conf))
    os.utime(p, (time.time() + 2,) * 2)   # a coarse clock must not hide the edit
    assert config.site("fallback") == "desk-bb", "an edited routing file must be re-read, not served from cache"


def test_take_sees_a_new_brief_and_an_ended_job_at_once(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo")

    def put(name):
        f = st.root / "queue" / f"{name}.md"
        f.write_text(f"cwd: {repo}\nlane: any\ndo it\n")
        os.utime(f, (time.time() - 60,) * 2)

    put("a")
    assert r.take("free")["id"] == "a"            # a brief added is taken at once
    put("b")                                       # a new brief arrives while a job holds the repo
    assert r.take("free") is None, "a job holding the repo blocks the new brief"
    r.running.clear()                              # the job ended
    (st.root / "taken" / "a.md").unlink()
    assert r.take("free")["id"] == "b", "an ended job frees the repo on the next tick"
