# merged from test_quality_1223.py
"""Stage-1 defects (12-23): media artifacts reach a box, log-only rulings count, the day cap applies, one header-key
list, resolver ids do not nest, and the two shipped fixes (host_hold_line, save_wip where: host) get a test."""
import datetime as dt
import importlib.machinery, importlib.util, pathlib, subprocess, sys, time, types
import pytest
REPO = pathlib.Path(__file__).resolve().parent.parent


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout


def _repo(path):  # a temp git repo with one commit
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main"); (path / "a").write_text("x\n"); _git(path, "add", "a"); _git(path, "commit", "-qm", "base")
    return path


def _swarm():
    loader = importlib.machinery.SourceFileLoader("swq", str(REPO / "src/swarm/cli.py"))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("swq", loader)); loader.exec_module(m)
    return m


def test_media_step_puts_the_default_artifact_in_the_worktree_and_ships_it(tmp_path, monkeypatch):
    from swarm.app import runner
    run = runner()
    from swarm.addons import media as media_jobs
    monkeypatch.setattr(run, "OUT", tmp_path / "out"); (tmp_path / "out").mkdir(); monkeypatch.setattr(run, "ROOT", tmp_path)
    repo = _repo(tmp_path / "repo"); wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "lane/j-swarm"], check=True, capture_output=True)
    tree = (str(repo), wt, "lane/j-swarm", "main")

    def fake(job, spec, *, cwd=None, out_dir=None, dest=None, root=None, default_prompt=None):
        p = pathlib.Path(dest) if dest else pathlib.Path(out_dir) / f"{job}.wav"
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text("WAV"); return {"artifact": str(p)}
    monkeypatch.setattr(media_jobs, "fetch", fake)
    task = {"id": "j", "brief": "make music", "opts": {"media": "music calm", "where": "sandbox"}}
    assert run.media_step("any", task, tree, str(wt)) is None and str(wt) in (task.get("media_artifact") or "")
    assert _git(wt, "log", "-1", "--format=%s").strip() == "media artifact for j"

    def globbed(job, spec, *, cwd=None, out_dir=None, dest=None, root=None, default_prompt=None):   # a brief's out: may hold git pathspec magic
        p = wt / ":(top)*"; p.write_text("WAV"); (wt / "secret.env").write_text("k"); return {"artifact": str(p)}
    monkeypatch.setattr(media_jobs, "fetch", globbed)
    assert run.media_step("any", {"id": "j4", "brief": "x", "opts": {"media": "music calm"}}, tree, str(wt)) is None
    assert _git(wt, "show", "--format=", "--name-only", "HEAD").split() == [":(top)*"] and "?? secret.env" in _git(wt, "status", "--porcelain")
    (wt / "secret.env").unlink()

    def outside(job, spec, *, cwd=None, out_dir=None, dest=None, root=None, default_prompt=None):
        p = tmp_path / f"{job}.wav"; p.write_text("WAV"); return {"artifact": str(p)}
    monkeypatch.setattr(media_jobs, "fetch", outside)
    done = run.media_step("any", {"id": "j2", "brief": "x", "opts": {"media": "music calm", "where": "sandbox"}}, tree, str(wt))
    assert done and "worktree" in done[0], done
    assert run.media_step("any", {"id": "j3", "brief": "x", "opts": {"media": "music calm", "where": "host"}}, tree, str(wt)) is None


def test_rulings_only_in_the_log_count_for_outcome_and_status_nochange(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    for n in ("done", "taken", "queue", "out", "work"): (tmp_path / n).mkdir()
    brief = ("Rule on 1 old unmerged branch.\nWrite /x/rulings/residue-x-1-1223.tsv: branch<TAB>sha<TAB>ruling; one row per branch, all 1.\n"
             "If that path is not writable, print the rows between TSV-BEGIN and TSV-END.\n")
    (tmp_path / "done" / "residue-x-1-1223.md").write_text("cwd: /w/repo\nlane: free\n" + brief)
    (tmp_path / "out" / "residue-x-1-1223.free.log").write_text("TSV-BEGIN\nlane/1\tabc1234\tin-main\trun.py:1\tok\nTSV-END\n" + "x\n" * 3000)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    o = T.outcome("residue-x-1-1223", "free", "noop", "no-change", now, now, [])
    assert o["ok"] == 1 and o["fail_cause"] is None, o
    assert T.status_nochange(["t", "free", "residue-x-1-1223", "noop", "no-change", "10s", "residue-x-1-1223.free.log"]) is False

    (tmp_path / "out" / "residue-x-1-1223.free.log").write_text("x\n" * 3000)
    o2 = T.outcome("residue-x-1-1223", "free", "noop", "no-change", now, now, [])
    assert o2["ok"] == 0 and o2["fail_cause"] == "noop", o2
    assert T.status_nochange(["t", "free", "residue-x-1-1223", "noop", "no-change", "10s", "residue-x-1-1223.free.log"]) is True


def test_budget_missing_day_usd_still_applies_the_zero_day_cap():
    from swarm.addons import media as m
    calls = []
    with pytest.raises(m.Refused, match="day_cap"):
        m.Budget(conf={"job_usd": 1, "prices": {"img": 0.1}}).call("img", 1, lambda model, units: calls.append(model))
    assert calls == []
    b = m.Budget(conf={"job_usd": 1, "prices": {"img": 0.1}})
    assert b.day_cap == 0 and b.day_spent == 0


def test_media_is_in_one_header_key_list_built_from_routing():
    from swarm.core import config as routing
    from swarm.core import brief as B
    from swarm.core import history as sr
    sw = _swarm()
    assert "media" in routing.HEADER_KEYS and "media" in sw.KEYS and sw.OPTIONAL.match("media:") and sr.OPTION_RE.match("media:")
    assert "media" in B.KEYS
    text = "cwd: /x\nlane: any\nmedia: music calm\nwhere: host\nby: run:a\nDo it.\n"
    h, body = sw.header(text)
    assert h.get("media") == "music calm" and h.get("where") == "host" and h.get("by") == "run:a" and body.startswith("Do it.")
    bh, bbody = B.parse_headers(text)
    assert bh.get("media") == "music calm" and bh.get("where") == "host" and bh.get("by") == "run:a"
    assert bbody.startswith("Do it.")


def test_a_resolver_is_never_nested_and_never_taken_for_its_parent():
    from swarm.core.landing import train as M
    assert M._resolver_id("res-res-foo") == M._resolver_id("foo") == "res-foo"
    assert M._base_tid("res-pp-cont") == "res-pp" and M._base_tid("rb-bar") == "rb-bar"


def test_no_resolver_is_queued_for_a_repo_the_train_does_not_land(tmp_path, monkeypatch):
    from swarm.core.landing import testrun, train as M
    root = tmp_path / "root"
    for n in ("work", "out", "queue", "done", "taken"): (root / n).mkdir(parents=True)
    (root / "STATUS.tsv").write_text("")
    monkeypatch.setattr(M, "ROOT", root); monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: False)
    repo = _repo(tmp_path / "repo"); J = "".join(f"j{i}\n" for i in range(20))
    (repo / "j.txt").write_text(J); _git(repo, "add", "j.txt"); _git(repo, "commit", "-qm", "jbase")
    _git(repo, "checkout", "-q", "-b", "lane/x-swarm", "main")
    (repo / "j.txt").write_text("theirs\n" + J[4:]); _git(repo, "add", "j.txt"); _git(repo, "commit", "-qm", "work x")
    _git(repo, "checkout", "-q", "main")
    (repo / "j.txt").write_text("mine\n" + J[4:]); _git(repo, "add", "j.txt"); _git(repo, "commit", "-qm", "main moves")
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(root / "work" / "x"), "lane/x-swarm"], check=True, capture_output=True)
    (root / "STATUS.tsv").write_text("10:00Z\tpa\tx\tok\tcommits=1\n")
    M.run_tick(root=root, cfg={"auto": [], "pr_only": [], "tests": {}}, now=time.time())
    assert not (root / "queue" / "res-x.md").exists()


def test_host_hold_line_and_save_wip_keep_where_host(tmp_path, monkeypatch):
    sw = _swarm()
    monkeypatch.setattr(sw, "host_held", lambda root: True); (tmp_path / "queue").mkdir()
    monkeypatch.setattr(sw.offload, "boxes_configured", lambda: True)   # the box counts below are about a host with a box backend
    line = sw.host_hold_line({"lanes": {}}, tmp_path, {})
    assert line.startswith("held: host load ") and "box eligible" in line, line

    fake = types.ModuleType("run")
    fake.box_guards = lambda lane: True
    fake.offload_why = lambda *a, **k: None; fake.host_only = lambda *a, **k: False
    with monkeypatch.context() as mp:
        mp.setattr(sw, "runner", lambda: fake)
        subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
        for n in ("free-1", "blocked-1", "rv-x-1"):
            (tmp_path / "queue" / f"{n}.md").write_text(f"cwd: {tmp_path / 'r'}\nlane: any\nDo it.\n")
        fake.offload_why = lambda *a, **k: "load"
        fake.queued_block = lambda p, root=None: {"blocked-1": "overlap f.py with x", "rv-x-1": "repo cap 2/2"}.get(p.stem, "hold")
        assert "2 box eligible" in sw.host_hold_line({"lanes": {"a": {"tool": "opencode"}}}, tmp_path, {})

    monkeypatch.setattr(sw, "host_held", lambda root: False)
    assert sw.host_hold_line({"lanes": {}}, tmp_path, {}) == ""

    from swarm.app import runner
    run = runner()
    for n in ("queue", "taken", "done", "out", "work", "queue-parked"): (tmp_path / n).mkdir(exist_ok=True)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    for a in ("QUEUE", "TAKEN", "DONE", "OUT", "WORK"): monkeypatch.setattr(run, a, tmp_path / a.lower())
    for mod in (run._execute, run._worker):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
        for a in ("QUEUE", "TAKEN", "DONE", "OUT", "WORK"): monkeypatch.setattr(mod, a, tmp_path / a.lower(), raising=False)
    monkeypatch.setattr(run, "git", lambda cwd, *a: " M work" if a[:1] == ("status",) else ("3" if a[:1] == ("rev-list",) else ""))
    monkeypatch.setattr(run._worker, "git", lambda cwd, *a: " M work" if a[:1] == ("status",) else ("3" if a[:1] == ("rev-list",) else ""))
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=""))
    (tmp_path / "work" / "wh-1").mkdir()
    task = {"id": "wh-1", "cwd": str(tmp_path), "brief": "do it", "opts": {"where": "host", "host_why": "no box", "output": "o.txt"}}
    run.save_wip("free", task, (str(tmp_path), str(tmp_path / "work" / "wh-1"), "lane/wh-1-swarm", "0" * 40), "timed out, continue", None)
    text = (run.QUEUE / "wh-1-cont.md").read_text()
    assert "where: host\n" in text and "host_why: no box\n" in text
