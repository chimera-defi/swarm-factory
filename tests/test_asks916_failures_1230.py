"""ASKS 916: a 429/quota hold is persisted and never shortens a longer hold; a review ending without a verdict is
retried as a requeued wait and the review prompt always ends with the verdict line."""
import json, time

from conftest import lane, mkrepo
from fixtures_retry import boot


def test_a_rate_limit_hold_keeps_a_longer_existing_hold_and_is_persisted(swarm_stack, fake_bin, tmp_path, monkeypatch):
    stack = swarm_stack({"devin": lane(tool="devin", model="m", gateway="devin", cap=1, trailer_by_model={})}, tuning={"rate_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_bin.add("devin", 'echo "Error: Reached free model rate limit. Your limit will reset in 1 minute (at 02:01 UTC)."; exit 1\n')
    monkeypatch.setattr(time, "sleep", lambda *a: None)
    longer = time.time() + 3600
    run.paused["devin"] = longer; run.hold_causes["devin"] = "quota"
    state, _, _ = run.run("devin", {"id": "t-long", "cwd": str(tmp_path), "brief": "x\n", "opts": {}})
    assert state == "requeued", state
    assert run.paused["devin"] == longer, run.paused
    saved = json.loads((root / "pauses.json").read_text())
    assert saved["holds"].get("devin") == longer, saved


def test_a_quota_hold_on_a_lane_without_a_pool_is_persisted(swarm_stack, monkeypatch):
    st = swarm_stack({"g": lane(gateway="g")})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "held_at"):
        monkeypatch.setattr(r.pools, d, {})
    r._execute.quota_hold("g", {"id": "q"}, "status 429 rate limit exceeded, resets in 2 hours")
    assert r.paused.get("g", 0) > time.time() + 3600, r.paused
    saved = json.loads((st.root / "pauses.json").read_text())
    assert saved["holds"].get("g", 0) > time.time() + 3600, saved


def test_a_review_prompt_always_ends_with_the_verdict_line(swarm_stack):
    run = swarm_stack({"g": lane()}).load("run")
    p = run.job_prompt("Review the diff.", "/r", None, 3600, False, "Review the diff.", kind="review")
    assert p.rstrip().splitlines()[-1] == "End with a final line: VERDICT: land | fix | drop, one reason, and the commands you ran."
    assert not run.job_prompt("Build it.", "/r", None, 3600, False, "Build it.", kind="build").endswith("VERDICT: land | fix | drop, one reason, and the commands you ran.")


def test_a_review_with_dirty_area_and_no_verdict_requeues_as_wait(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    from swarm.core import worker as _worker

    f = root / "taken" / "rv-dirty.md"
    f.write_text(f"cwd: {repo}\nlane: any\nIndependent review.\n")
    (root / "out" / "rv-dirty.plain.log").write_text("findings only, no verdict\n")
    run.active["plain"] = 1
    task = {"id": "rv-dirty", "cwd": str(repo), "key": f"{repo}#rv", "brief": "Independent review.\n", "file": f, "opts": {}}
    run.running.append(task["key"])
    _worker._finish("plain", task, "ok", "commits=0 sha=abc dirty=1", "rv-dirty.plain.log", 0.0)
    assert (root / "queue" / "rv-dirty-retry.md").exists()
    row = [r for r in (l.split("\t") for l in (root / "STATUS.tsv").read_text().splitlines()) if len(r) > 3 and r[2] == "rv-dirty"][0]
    assert row[3] == "requeued", row


def _run(swarm_stack, tmp_path):
    from conftest import point_root
    st = swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner(); point_root(st.root, run)
    return run, st.root, mkrepo(tmp_path / "repo")
