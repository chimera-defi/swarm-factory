"""Paper cuts 1231: waiting reviews before equal/lower priority builds, queue ETA names what is ahead, ls reason column in one pass."""
import argparse, json, os, time

from conftest import lane, mkrepo


def _queue(st, tid, repo, body="Fix a.txt and commit.\n", age=60):
    f = st.root / "queue" / f"{tid}.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - age,) * 2)
    return f


def test_a_waiting_review_is_taken_before_a_build_of_equal_or_lower_priority(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a")})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    _queue(st, "fix-old", repo, age=120)
    _queue(st, "rv-new", repo, "Review the branch.\n", age=30)
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    assert r.take("a")["id"] == "rv-new"
    _queue(st, "rv-low", repo, "priority: 4\nReview.\n", age=10)
    _queue(st, "fix-high", repo, "priority: 7\nFix.\n", age=5)
    assert r.take("a")["id"] == "fix-high", "a higher-priority build still goes first"


def test_eta_names_the_jobs_placed_ahead(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a")})
    repo = mkrepo(tmp_path / "repo")
    _queue(st, "fix-old", repo, age=120)
    _queue(st, "fix-new", repo, age=30)
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw, "drain_rate", lambda: 6.0)
    eta = sw.queue_eta("fix-new")
    assert "placed ahead: fix-old" in eta, eta


def test_ls_has_a_reason_column_computed_once_for_queued_jobs(swarm_stack, tmp_path, monkeypatch, capsys):
    st = swarm_stack({"a": lane(model="f/a", gateway="a")})
    st.load("run")
    repo = mkrepo(tmp_path / "repo")
    _queue(st, "fix-one", repo)
    _queue(st, "fix-two", repo)
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    from swarm.core import claim
    calls = []
    real = claim.taken_slots
    monkeypatch.setattr(claim, "taken_slots", lambda root=None: calls.append(1) or real(root))
    monkeypatch.setattr(claim, "blocked_detail", lambda *a, **k: "repo cap 1/1")
    sw.cmd_ls(argparse.Namespace(json=True))
    out = json.loads(capsys.readouterr().out)
    assert [e["reason"] for e in out if e["state"] == "queued"] == ["repo cap 1/1", "repo cap 1/1"]
    assert len(calls) <= 1
    sw.cmd_ls(argparse.Namespace(json=False))
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split("\t")[-1] == "reason" and "repo cap 1/1" in lines[1]
