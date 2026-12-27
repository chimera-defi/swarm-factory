"""Seeded chaos/property tests for the landing pipeline invariants: vetoes, scope, archive, rejection and stamps."""
import datetime as dt
import json
import os
import pathlib
import random
import subprocess
import time

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, train_state


def _clear_caches():
    from swarm.core.landing import ready, reject
    ready._STATES.clear()
    ready._LISTS.clear()
    ready._ordered.cache_clear()
    reject._CACHE.clear()
    reject._tip_ids.cache_clear()


def _review(root, tid, prefix, verdict, at=None):
    out = pathlib.Path(root) / "out"
    out.mkdir(parents=True, exist_ok=True)
    log = out / f"{prefix}-{tid}.plain.log"
    log.write_text(f"VERDICT: {verdict}\n")
    if at is not None:
        os.utime(log, (at, at))
    with open(pathlib.Path(root) / "STATUS.tsv", "a") as fh:
        fh.write(f"{time.strftime('%H:%MZ', time.gmtime())}\tplain\t{prefix}-{tid}\treviewed\t{verdict}\n")
    return log


def _train_stack(swarm_stack):
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    return M, st.root


def _two_cfg(*repos):
    return {"auto": [str(r) for r in repos], "tests": {pathlib.Path(r).name: "true" for r in repos}}


def test_veto_safety_ready_and_train_never_merge_drop_or_missing_second(swarm_stack, tmp_path, monkeypatch):
    from swarm.core import config
    for seed in range(3):
        _clear_caches()
        rng = random.Random(seed)
        M, root = _train_stack(swarm_stack)
        repo = mkrepo(tmp_path / f"veto{seed}")
        sfx = f"{seed}{rng.randrange(1000):03d}"
        drop_word = rng.choice(["drop", "fix first"])
        branches = {}

        for tag, edits in ((f"drop{sfx}", [(f"d_{sfx}.txt", f"drop {rng.random()}\n")]),
                           (f"newer{sfx}", [(f"n_{sfx}.txt", f"newer {rng.random()}\n")]),
                           (f"second{sfx}", [(f"s_{sfx}.txt", f"second {rng.random()}\n")])):
            br = make_branch(repo, tag, edits)
            add_worktree(root, repo, tag)
            branches[tag] = br

        _review(root, f"drop{sfx}", "rv", drop_word)
        now = time.time()
        _review(root, f"newer{sfx}", "rv", "land", at=now + 5)
        _review(root, f"newer{sfx}", "rv2", "drop", at=now + 15)
        _review(root, f"second{sfx}", "rv", "land")
        (root / "queue" / f"rv2-second{sfx}.md").write_text(f"cwd: {repo}\nlane: any\nSecond review.\n")

        monkeypatch.setattr(config, "review_rule", lambda: (True, False))
        cfg = land_cfg(repo)
        rows = {r[1]: r for r in M._ready_rows(root, cfg)}
        for br in branches.values():
            assert rows[br][5] != "READY", (seed, br, rows[br])
        assert "drop" in rows[branches[f"newer{sfx}"]][6].lower(), rows[branches[f"newer{sfx}"]]
        assert "second review" in rows[branches[f"second{sfx}"]][6], rows[branches[f"second{sfx}"]]

        before = git(repo, "rev-parse", "main").strip()
        M.run_tick(root=root, cfg=cfg, now=time.time())
        assert git(repo, "rev-parse", "main").strip() == before, seed
        for br in branches.values():
            assert train_state(root, br).get("state") != "merged", (seed, br)
        for f in (f"d_{sfx}.txt", f"n_{sfx}.txt", f"s_{sfx}.txt"):
            assert not (repo / f).exists(), (seed, f)


def test_veto_safety_resolver_reentry_keeps_drop_and_second_review_vetoes(swarm_stack, tmp_path, monkeypatch):
    from swarm.core import config
    for seed in range(3):
        _clear_caches()
        rng = random.Random(100 + seed)
        M, root = _train_stack(swarm_stack)
        repo = mkrepo(tmp_path / f"reentry{seed}")
        sfx = f"r{seed}{rng.randrange(1000):03d}"
        drop_word = rng.choice(["drop", "fix"])
        now = time.time()
        rows = {}
        for tag, edits in ((f"drop{sfx}", [(f"rd_{sfx}.txt", f"x {rng.random()}\n")]),
                           (f"newer{sfx}", [(f"rn_{sfx}.txt", f"y {rng.random()}\n")]),
                           (f"second{sfx}", [(f"rs_{sfx}.txt", f"z {rng.random()}\n")])):
            br = make_branch(repo, tag, edits)
            add_worktree(root, repo, tag)
            rid = f"res-{tag}"
            (root / "done" / f"{rid}.md").write_text(f"cwd: {repo}\nlane: any\nresolved ok\n")
            rows[br] = {"state": "resolving", "res_id": rid, "repo": str(repo), "job_tid": tag, "attempts": 1}

        _review(root, f"drop{sfx}", "rv", drop_word)
        _review(root, f"newer{sfx}", "rv", "land", at=now + 5)
        _review(root, f"newer{sfx}", "rv2", "drop", at=now + 15)
        _review(root, f"second{sfx}", "rv", "land")
        (root / "queue" / f"rv2-second{sfx}.md").write_text(f"cwd: {repo}\nlane: any\nSecond review.\n")
        (root / "train.json").write_text(json.dumps({"branches": rows}))
        monkeypatch.setattr(config, "review_rule", lambda: (True, False))

        before = git(repo, "rev-parse", "main").strip()
        M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
        assert git(repo, "rev-parse", "main").strip() == before, seed
        for br in rows:
            st = train_state(root, br)
            assert st.get("state") not in ("merged", "tested"), (seed, br, st)
        for f in (f"rd_{sfx}.txt", f"rn_{sfx}.txt", f"rs_{sfx}.txt"):
            assert not (repo / f).exists(), (seed, f)


def test_scope_isolation_only_repo_and_only_branch_never_touch_other_work(swarm_stack, tmp_path):
    for seed in range(2):
        _clear_caches()
        rng = random.Random(200 + seed)
        M, root = _train_stack(swarm_stack)
        repo_a = mkrepo(tmp_path / f"scopea{seed}")
        repo_b = mkrepo(tmp_path / f"scopeb{seed}")
        tid_a, tid_b, tid_c = f"a{seed}", f"b{seed}", f"c{seed}"
        br_a = make_branch(repo_a, tid_a, [(f"a_{seed}.txt", f"a {rng.random()}\n")])
        add_worktree(root, repo_a, tid_a)
        br_b = make_branch(repo_b, tid_b, [(f"b_{seed}.txt", f"b {rng.random()}\n")])
        add_worktree(root, repo_b, tid_b)
        br_c = make_branch(repo_b, tid_c, [(f"c_{seed}.txt", f"c {rng.random()}\n")])
        add_worktree(root, repo_b, tid_c)
        for tid in (tid_a, tid_b, tid_c):
            _review(root, tid, "rv", "land")

        other_wait = f"lane/gone{seed}-swarm"
        other_rows = {
            other_wait: {"state": "waiting-resolver", "repo": str(repo_b), "note": "conflict: a.txt"},
            br_c: {"state": "resolving", "res_id": f"res-{tid_c}", "repo": str(repo_b), "job_tid": tid_c, "attempts": 1},
        }
        (root / "done" / f"res-{tid_c}.md").write_text(f"cwd: {repo_b}\nlane: any\nresolved ok\n")
        (root / "train.json").write_text(json.dumps({"branches": other_rows}))
        cfg = _two_cfg(repo_a, repo_b)
        before_b = git(repo_b, "rev-parse", "main").strip()

        M.run_tick(root=root, cfg=cfg, now=time.time(), only_repo=repo_a)
        assert train_state(root, br_a).get("state") == "merged", seed
        assert not (repo_b / f"b_{seed}.txt").exists() and not (repo_b / f"c_{seed}.txt").exists(), seed
        assert train_state(root, br_b) == {} and train_state(root, br_c) == other_rows[br_c], seed
        assert train_state(root, other_wait) == other_rows[other_wait], seed
        assert git(repo_b, "rev-parse", "main").strip() == before_b, seed

        # only_branch: a sibling branch in the same repo and its pre-existing resolver rows stay untouched
        repo_c = mkrepo(tmp_path / f"scopec{seed}")
        t1, t2 = f"x{seed}", f"y{seed}"
        br1 = make_branch(repo_c, t1, [(f"x_{seed}.txt", f"x {rng.random()}\n")])
        add_worktree(root, repo_c, t1)
        br2 = make_branch(repo_c, t2, [(f"y_{seed}.txt", f"y {rng.random()}\n")])
        add_worktree(root, repo_c, t2)
        _review(root, t1, "rv", "land")
        _review(root, t2, "rv", "land")
        wait2 = f"lane/waity{seed}-swarm"
        rows2 = {
            wait2: {"state": "waiting-resolver", "repo": str(repo_c), "note": "conflict: x.txt"},
            br2: {"state": "resolving", "res_id": f"res-{t2}", "repo": str(repo_c), "job_tid": t2, "attempts": 1},
        }
        (root / "done" / f"res-{t2}.md").write_text(f"cwd: {repo_c}\nlane: any\nresolved ok\n")
        (root / "train.json").write_text(json.dumps({"branches": rows2}))
        M.run_tick(root=root, cfg=land_cfg(repo_c), now=time.time(), only_branch=br1)
        assert train_state(root, br1).get("state") == "merged", seed
        assert not (repo_c / f"y_{seed}.txt").exists(), seed
        assert train_state(root, br2) == rows2[br2] and train_state(root, wait2) == rows2[wait2], seed


def _branch_with_commit(repo, name, files=None, empty=False):
    git(repo, "checkout", "-q", "-b", name, "main")
    if empty:
        git(repo, "commit", "-q", "--allow-empty", "-m", name)
    else:
        for f, text in files:
            (pathlib.Path(repo) / f).write_text(text)
            git(repo, "add", f)
        git(repo, "commit", "-qm", name)
    git(repo, "checkout", "-q", "main")
    return git(repo, "rev-parse", name).strip()


def test_archive_safety_diff_errors_and_unproven_branches_never_archive(swarm_stack, tmp_path, monkeypatch):
    from swarm.core.landing import archive as A, state as landing_state
    st = swarm_stack({"plain": lane()})
    root = st.root
    real_run = landing_state.run_git
    for seed in range(4):
        rng = random.Random(300 + seed)
        repo = mkrepo(tmp_path / f"arch{seed}")
        unmerged = _branch_with_commit(repo, f"lane/unmerged{seed}-swarm", [(f"u_{seed}.txt", f"u {rng.random()}\n")])
        failed = _branch_with_commit(repo, f"lane/difffail{seed}-swarm", [(f"f_{seed}.txt", f"f {rng.random()}\n")])
        empty = _branch_with_commit(repo, f"lane/empty{seed}-swarm", empty=True)
        dropped = _branch_with_commit(repo, f"lane/dropped{seed}-swarm", [(f"d_{seed}.txt", f"d {rng.random()}\n")])
        with open(root / "STATUS.tsv", "a") as fh:
            for tag in (f"unmerged{seed}", f"difffail{seed}", f"empty{seed}", f"dropped{seed}"):
                fh.write(f"2026-01-01T00:00Z\tplain\t{tag}\tok\t\n")
        with open(root / "dropped.tsv", "a") as fh:
            fh.write(f"lane/dropped{seed}-swarm\trejected:chaos-{seed}\n")

        def flaky(repo_dir, *args, **kw):
            if args and args[0] == "diff" and any(failed in str(a) for a in args):
                if seed % 2:
                    return subprocess.CompletedProcess(["git"], 128, "", "fatal: simulated diff error")
                return None
            return real_run(repo_dir, *args, **kw)

        monkeypatch.setattr(landing_state, "run_git", flaky)
        items, skips = A.plan(root, str(repo))
        by_name = {it["name"]: it for it in items}
        assert f"lane/unmerged{seed}-swarm" not in by_name, (seed, by_name)
        assert f"lane/difffail{seed}-swarm" not in by_name, (seed, by_name)
        assert skips.get("git-error", 0) >= 1, (seed, skips)
        assert by_name[f"lane/empty{seed}-swarm"]["how"] == "empty, no code", (seed, by_name)
        assert by_name[f"lane/dropped{seed}-swarm"]["how"].startswith("dropped"), (seed, by_name)

        A.apply(root, str(repo), items)
        heads = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/").split()
        archived = git(repo, "for-each-ref", "--format=%(refname)", "refs/archive/lane/").split()
        for tag in (f"unmerged{seed}", f"difffail{seed}"):
            assert f"lane/{tag}-swarm" in heads and f"refs/archive/lane/{tag}-swarm" not in archived, (seed, tag)
        for tag in (f"empty{seed}", f"dropped{seed}"):
            assert f"refs/archive/lane/{tag}-swarm" in archived, (seed, tag)
        assert unmerged and failed and empty and dropped


def test_rejection_content_patch_id_survives_wrapping_and_rebase(swarm_stack, tmp_path):
    from swarm.core.landing import reject
    st = swarm_stack({"plain": lane()})
    root = st.root
    for seed in range(4):
        _clear_caches()
        rng = random.Random(400 + seed)
        repo = mkrepo(tmp_path / f"rej{seed}")
        rejected_branch = f"lane/rej{seed}-swarm"
        target = f"payload_{seed}_{rng.randrange(10000)}.txt"
        payload = f"rejected content {seed} {rng.random()}\n"
        create = _branch_with_commit(repo, rejected_branch, [(target, payload)])
        reason = rng.choice(["wrong", "incomplete", "tests-fail", "off-brief", "bloat", "bad-brief"])
        with open(root / "dropped.tsv", "a") as fh:
            fh.write(f"{rejected_branch}\trejected:{reason}\n")

        # wrapped with random extra commits before and after the rejected commit
        wrapped = f"lane/wrap{seed}-swarm"
        git(repo, "checkout", "-q", "-b", wrapped, "main")
        for i in range(rng.randint(1, 3)):
            p = f"pre_{seed}_{i}.txt"
            (pathlib.Path(repo) / p).write_text(f"pre {i} {rng.random()}\n")
            git(repo, "add", p)
            git(repo, "commit", "-qm", f"pre {i}")
        git(repo, "cherry-pick", create)
        for i in range(rng.randint(1, 3)):
            p = f"post_{seed}_{i}.txt"
            (pathlib.Path(repo) / p).write_text(f"post {i} {rng.random()}\n")
            git(repo, "add", p)
            git(repo, "commit", "-qm", f"post {i}")
        git(repo, "checkout", "-q", "main")

        bad, why = reject.rejected(root, repo, wrapped)
        assert bad and "same content as rejected work" in why, (seed, bad, why)

        # main moves elsewhere, the rejected commit is rebased/cherry-picked onto the new main
        _clear_caches()
        move = f"main_moved_{seed}.txt"
        (pathlib.Path(repo) / move).write_text(f"moved {rng.random()}\n")
        git(repo, "add", move)
        git(repo, "commit", "-qm", "main moves")
        rebased = f"lane/rebased{seed}-swarm"
        git(repo, "checkout", "-q", "-b", rebased, "main")
        git(repo, "cherry-pick", create)
        git(repo, "checkout", "-q", "main")
        bad2, why2 = reject.rejected(root, repo, rebased)
        assert bad2 and "same content as rejected work" in why2, (seed, bad2, why2)

        clean = f"lane/clean{seed}-swarm"
        _branch_with_commit(repo, clean, [(f"other_{seed}_{rng.randrange(10000)}.txt", f"clean {rng.random()}\n")])
        assert not reject.rejected(root, repo, clean)[0], seed


def test_cycle_stamp_monotonic_across_year_rollover_mixed_formats(tmp_path):
    from swarm.addons import land_share as L
    for seed in range(12):
        rng = random.Random(500 + seed)
        root = tmp_path / f"cycle{seed}"
        for d in ("queue", "taken", "done"):
            (root / d).mkdir(parents=True)
        t = dt.datetime(2026, 12, 31, 23, 20, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=rng.randrange(0, 35))
        n = rng.randint(6, 9)
        times = [t]
        for _ in range(n - 1):
            t += dt.timedelta(minutes=rng.randint(8, 24))
            times.append(t)
        assert times[0].year == 2026 and times[-1].year == 2027, times
        formats = [rng.choice(["legacy", "new"]) for _ in range(n)]
        if all(f == "legacy" for f in formats):
            formats[0] = "new"
        if all(f == "new" for f in formats):
            formats[-1] = "legacy"
        expected = []
        paths = {}
        for t, fmt in zip(times, formats):
            kind = rng.choice([L.PREP, L.HOST])
            folder = rng.choice(["queue", "taken", "done"])
            stamp = t.strftime("%m%d%H%M" if fmt == "legacy" else "%Y%m%d%H%M")
            pid = f"{kind}-repo-{stamp}"
            p = root / folder / f"{pid}.md"
            p.write_text(f"{fmt} {rng.random()}\n")
            mtime = (t + dt.timedelta(seconds=rng.uniform(0, 7200))).timestamp()
            os.utime(p, (mtime, mtime))
            expected.append((t.timestamp(), pid))
            paths[pid] = p
        assert any(f == "legacy" for f in formats) and any(f == "new" for f in formats)

        cycle = L._cycle(root, "repo")
        pids = [pid for _, _, pid in cycle]
        assert pids == [pid for _, pid in expected], (seed, pids, expected)
        got_times = [L._stamp_time(paths[pid], pid.rsplit("-", 1)[1]) for _, _, pid in cycle]
        assert got_times == [t for t, _ in expected], (seed, got_times, expected)
        assert all(a < b for a, b in zip(got_times, got_times[1:])), (seed, got_times)
