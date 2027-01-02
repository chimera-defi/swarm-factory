"""Standing fill spreads sweeps across repos and kinds and pins work to lanes that can take it, instead of a lane:any flood for one repo."""
import os, pathlib, subprocess, sys, time

from conftest import REPO, commit, lane, mkrepo

LANES = {
    "commandcode": lane(cap=1), "fireworks": lane(cap=1), "omp": lane(cap=1), "vercel": lane(cap=1),
    "hamster": lane(tool="hamster", model="hamster/model", gateway="zen", cap=1, keep_pins="always"),
    "devinhaiku": lane(tool="devin", model="devin/model", gateway="devinhaiku", cap=1, any=False, keep_pins="always"),
    "subq": lane(tool="subq", model=None, gateway="subq", cap=1, only="rv", keep_pins="always"),
}
NAMES = "abcdefgh"


def _repos(tmp_path):
    out = []
    for c in NAMES:
        r = mkrepo(tmp_path / f"repo-{c}")
        commit(r, "recent touch", time.time() - 60)
        out.append(r)
    return out


def _config(st, tmp_path, repos):
    return st


def _aging(q):
    q = sorted(q, key=lambda f: f.stat().st_mtime_ns)
    now = time.time()
    for i, f in enumerate(q):
        os.utime(f, (now - 3600 + i, now - 3600 + i))
    return q


def _old_queue(st, tmp_path, repos):
    """The old fill: every enabled kind for each repo in repo-major order, all lane: any."""
    fm = st.load("swarm.fill")
    files = []
    for repo in repos:
        for kind, text in fm.KIND.items():
            if kind in fm.skip_kinds(): continue
            p = st.root / "queue" / f"{kind}-{repo.name}-20261231.md"
            p.write_text(f"cwd: {repo}\nlane: any\n{text}{fm.TAIL}")
            files.append(p)
    return _aging(files)


def _new_fill(st):
    import re
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    env.pop("SWARM_SWEEP_DUE", None)
    p = subprocess.run([sys.executable, str(REPO / "src/swarm/fill.py"), "r1"], cwd=REPO, env=env, capture_output=True, text=True, timeout=90)
    assert p.returncode == 0, p.stderr
    order = re.findall(r"(?m)^queued (\S+) \(lane", p.stdout + p.stderr)
    q = {f.stem: f for f in (st.root / "queue").glob("*.md")}
    files = [q[i] for i in order if i in q] or list(q.values())
    return _aging(files)


def _stack(swarm_stack, tmp_path, repos):
    return swarm_stack(LANES, repos={"public": [r.name for r in repos], "workspace": str(tmp_path) + "/"},
                       fill={"skip": []}, landing={"auto": [str(r) for r in repos]},
                       kinds={"build": list(LANES), "review": list(LANES)})


def _take_counts(run):
    ok, refused = 0, {}
    for name in LANES:
        t = run.take(name)
        if t: ok += 1
        else: refused[run.refuse_why.get(name, "none")] = refused.get(run.refuse_why.get(name, "none"), 0) + 1
    return ok, refused


def _oldest_refusals(run, tmp_path):
    from swarm.core import brief
    f = min((f for f in (run.ROOT / "queue").glob("*.md")), key=lambda p: p.stat().st_mtime)
    text = f.read_text(); headers, body = brief.parse_headers(text); opts = brief.options(headers)
    cwd, want = headers["cwd"], headers.get("lane", "any")
    counts = {}
    for name in LANES:
        why = run.lane_refuses_brief(name, f.stem, want, cwd, body, opts, f.stem.startswith("rv"), 1, time.time() - f.stat().st_mtime)
        key = why or "take"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _stem_repo(stem):
    return stem.rsplit("-", 1)[0].split("-", 1)[1]


def test_standing_fill_spreads_repos_kinds_and_pins_takeable_lanes(swarm_stack, tmp_path):
    repos = _repos(tmp_path)
    old = _stack(swarm_stack, tmp_path, repos)
    _old_queue(old, tmp_path, repos)
    run_old = old.load("run")
    ok_old, refused_old = _take_counts(run_old)
    assert ok_old == 4 and refused_old == {"kind": 3}, (ok_old, refused_old)

    new = _stack(swarm_stack, tmp_path, repos)
    q = _new_fill(new)
    lanes = [f.read_text().split("lane: ", 1)[1].splitlines()[0] for f in q]
    repos_queued = {_stem_repo(f.stem) for f in q}
    kinds_queued = {f.stem.split("-")[0] for f in q}
    assert len(repos_queued) == len(NAMES) and len(kinds_queued) >= 3, (repos_queued, kinds_queued)
    assert len(set(lanes) - {"any"}) >= 4, lanes
    assert any(l == "hamster" for l in lanes) and any(l == "devinhaiku" for l in lanes), lanes
    assert not any(l == "subq" for l in lanes), "a review-only tool gets no build sweep pin"
    # neighbours in the fill order differ in repo and kind rather than flooding one repo first
    assert all(_stem_repo(q[i].stem) != _stem_repo(q[i + 1].stem) for i in range(min(6, len(q) - 1)))
    run_new = new.load("run")
    ok_new, refused_new = _take_counts(run_new)
    from swarm.core import brief as _b
    for f in (new.root / "queue").glob("*.md"):
        h, bd = _b.parse_headers(f.read_text()); o = _b.options(h)
        if h.get("lane") == "devinhaiku":
            print("DBG", f.stem, h.get("cwd"), "model", o.get("model"), run_new.lane_refuses_brief("devinhaiku", f.stem, h.get("lane"), h.get("cwd"), bd, o, False, 1, 100))
            break
    assert ok_new == 6 and refused_new == {"kind": 1}, (ok_new, refused_new)
    assert refused_new.get("repo_cap", 0) == 0


def test_a_capped_repo_does_not_hold_the_head_of_the_fill_queue(swarm_stack, tmp_path):
    repos = _repos(tmp_path)
    old = _stack(swarm_stack, tmp_path, repos)
    _old_queue(old, tmp_path, repos)
    run_old = old.load("run")
    run_old.running.clear(); run_old.running.append(str(repos[0]))
    before = _oldest_refusals(run_old, tmp_path)
    assert before.get("repo cap", 0) == 6 and before.get("any off", 0) == 1, before

    new = _stack(swarm_stack, tmp_path, repos)
    (new.root / "taken" / "sec-repo-a-20261231.md").write_text(f"cwd: {repos[0]}\nlane: any\nFix a.py.\n")
    _new_fill(new)
    run_new = new.load("run")
    run_new.running.clear(); run_new.running.append(str(repos[0]))
    after = _oldest_refusals(run_new, tmp_path)
    assert after.get("repo cap", 0) == 0 and after.get("take", 0) >= 1, after


def test_fill_never_pins_a_build_to_an_rv_only_lane(swarm_stack, tmp_path):
    """A model-pinned brief no lane can claim sits in the queue forever: a build sweep must not pin to a lane whose `only` is rv."""
    from swarm.core import brief as _b
    repos = _repos(tmp_path)
    lanes = {"rvonly": lane(tool="hamster", model="particle-ai/particle-1", gateway="hamster", cap=8, only="rv", keep_pins="wait"),
             "commandcode": lane(cap=1)}
    st = swarm_stack(lanes, repos={"public": [r.name for r in repos], "workspace": str(tmp_path) + "/"},
                     fill={"skip": []}, landing={"auto": [str(r) for r in repos]}, kinds={"build": list(lanes), "review": list(lanes)})
    q = _new_fill(st)
    run = st.load("run")
    assert q, "fill queued nothing"
    for f in q:
        h, body = _b.parse_headers(f.read_text()); o = _b.options(h)
        assert h["lane"] != "rvonly", f.name
        if o.get("model"):
            why = run.lane_refuses_brief(h["lane"], f.stem, h["lane"], h["cwd"], body, o, f.stem.startswith("rv"), 1, 100)
            assert not why, (f.name, why)


def test_fill_does_not_stamp_a_model_pin_for_an_ignored_lane_pin(swarm_stack, tmp_path):
    """A lane in brief.ignored_lane_pins runs as lane:any, so fill must not stamp its fixed model: the brief would be claimed only while that lane can run."""
    from swarm.core import brief as _b
    repos = _repos(tmp_path)[:2]
    lanes = {"devinhaiku": lane(tool="devin", model="devin/model", gateway="devinhaiku", cap=2, privacy="any"),
             "commandcode": lane(cap=1)}
    st = swarm_stack(lanes, repos={"public": [r.name for r in repos], "workspace": str(tmp_path) + "/"},
                     fill={"skip": []}, landing={"auto": [str(r) for r in repos]},
                     brief={"ignored_lane_pins": ["devinhaiku"]},
                     kinds={"build": list(lanes), "review": list(lanes)})
    q = _new_fill(st)
    assert q, "fill queued nothing"
    for f in q:
        h, _body = _b.parse_headers(f.read_text()); o = _b.options(h)
        assert h["lane"] != "devinhaiku", f.name
        assert not o.get("model"), (f.name, o.get("model"))
    run = st.load("run")
    taken = [run.take("commandcode") for _ in range(len(q))]
    assert sum(1 for t in taken if t) >= 1, "free commandcode lane could not take the ignored-pin fill work"


def test_fill_never_pins_a_build_to_an_rv_only_lane(swarm_stack, tmp_path):
    """A model-pinned brief no lane can claim sits in the queue forever: a build sweep must not pin to a lane whose `only` is rv."""
    from swarm.core import brief as _b
    repos = _repos(tmp_path)
    lanes = {"rvonly": lane(tool="hamster", model="particle-ai/particle-1", gateway="hamster", cap=8, only="rv", keep_pins="wait"),
             "commandcode": lane(cap=1)}
    st = swarm_stack(lanes, repos={"public": [r.name for r in repos], "workspace": str(tmp_path) + "/"},
                     fill={"skip": []}, landing={"auto": [str(r) for r in repos]}, kinds={"build": list(lanes), "review": list(lanes)})
    q = _new_fill(st)
    run = st.load("run")
    assert q, "fill queued nothing"
    for f in q:
        h, body = _b.parse_headers(f.read_text()); o = _b.options(h)
        assert h["lane"] != "rvonly", f.name
        if o.get("model"):
            why = run.lane_refuses_brief(h["lane"], f.stem, h["lane"], h["cwd"], body, o, f.stem.startswith("rv"), 1, 100)
            assert not why, (f.name, why)
