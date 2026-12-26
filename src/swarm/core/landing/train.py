"""The landing pass, the one path that merges lane branches: gather items, order repos, then for each branch resolve state, stale base,
bring it up to date with main, test, read its review state, merge or mark it tested, tidy. merge_train.py holds the entry points.

Approved branches go first: already tested green on the current main, then the other approved ones, then the untested ones."""
import os, pathlib, time, types

from swarm.core import history, task as task_store
from swarm.core.landing import proof, ready as _rd, restack, reject as _rej
from swarm.core.landing.branch import (_active_holds, _hold_for, _hook_files, _live_hook_hold, _append_landed, _base_tid, _drop_job_reports, _drop_swarm_work, _dropped, _fork, _landed_skip, _main_ref, _moved_elsewhere, _ok_jobs, _park, _prep_repo,
                                       _proof, _ready_rows, _report_only_branch, _resolver_id, _review_none, _review_owner, _req_id, _save, _set, _stale_base, _state, _tree_gate,
                                       _repo_owner, _undo_blocklist, _upstream, _UP, _visual_proof_gap, _worktree, _write_landing, _g, git)
from swarm.core.landing.resolve import (_brief_done, _brief_text, _conflict_count, _conflict_hash, _conflict_text, _dropped_landed, _had_brief, _how, _main_intent,
                                        _enqueue, _queue_req_resolve, _queue_resolve, _queue_rv_resolve, _rebase_fresh_brief, _report_only_rv_conflict, _resolver_live, _review_branches,
                                        _review_refs, _rv_conflict_needs_resolve, _take_review_commits, _task_text)
from swarm.core.landing import state as landing_state
from swarm.core.landing.state import REPORT_FILE, is_blocked_undo, requested_files
from swarm.core.landing.testrun import (_batch_green, _box_gap, _dirty_tracked, _main_worktree, _refresh_tested, _run_tests, _sandbox_drain, _tests_for,
                                        _train_has_lane_commits)
from swarm.core.paths import ROOT

# Injected by merge_train.py; each default keeps this module importable and testable on its own.
_ROUTING_LOAD = lambda: {}                                  # routing.load
_ARCHIVE = lambda root, only: None                          # archive_land.hook
_TIDY_REAP = lambda repo, branches, root: None              # ops_loop.tidy_reap
_DB_PATH = lambda root: None                                # telemetry db_path

OPERATIONAL = ("res-", "resb-", "rb-", "rbb-", "req-", "prep-land", "surge-prep-land", "probe-", "split-")   # maintenance branches are inputs to their parent branch, not separately reviewable work
RED_TTL = 6 * 3600   # a cached test failure is run again after this
TIMEOUT_TTL = 1800
TRAILER = "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"

def _note_files(brst):
    """The conflicting files a waiting row's note names ('conflict: a,b'); empty when the note names none."""
    note = brst.get("note") or ""
    return set(note.split(": ", 1)[1].split(",")) - {""} if note.startswith("conflict") and ": " in note else set()

def _repo_key(repo, items, pass_no, rpass, served, auto):
    """Serve order for one repo: the swarm's own repo first among equals, then repos that missed passes (fairness),
    then mergeable work over PR-only, then the least recently served."""
    mergeable = os.path.realpath(repo) in auto
    own = os.path.realpath(repo) == os.path.realpath(ROOT)
    tier = 0 if mergeable and any(it[3] for it in items) else (1 if not mergeable else 2)
    # repos that missed passes age ahead of priority, so neither mergeable nor PR-only/unreviewed work starves;
    # when everything was served last pass all waits are 0 and the tier order wins
    wait = max(0, pass_no - 1 - rpass.get(repo, 0))
    return (-wait, 0 if own else 1, tier, rpass.get(repo, 0), served.get(repo, 0), -sum(1 for x in items if x[3]), repo)

class Pass:
    """One landing pass over every repo with work. An item is (branch, job id, repo name, approved)."""
    def __init__(self, root, cfg, now):
        self.root, self.cfg, self.now = root, cfg, now
        _UP.clear()
        self.st = _state(root)
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.st.get("merged_today", {}).get("date") != today:
            self.st["merged_today"] = {"date": today, "branches": []}
        self.results, self.stats = [], {"spawned": 0, "folded": 0, "cached": 0}
        self.by_repo, self.runs, self.reported = {}, {}, set()
        self.auto = set(restack.auto_repos(cfg, self.root))
        self.st["auto_repos"] = sorted(self.auto)
        self.local = tuple(os.path.realpath(os.path.expanduser(str(x))) + os.sep for x in cfg.get("local_auto", []))
        self.pr_only = {os.path.realpath(os.path.expanduser(str(x))) for x in cfg.get("pr_only", [])}
        self.tests = cfg.get("tests", {}) or {}
        self.per_tick = cfg.get("per_tick", 15)
        self.tested_any = False

    def is_auto(self, repo):   # local_auto: job repos under these dirs with no remote can never get an owner PR
        p = os.path.realpath(repo)
        return p in self.auto or (p.startswith(self.local) and not git(p, "remote"))

    def is_landing(self, repo):   # a repo the train lands (merges) or prepares an owner PR for; not a repo merely listed in train.json
        p = os.path.realpath(repo)
        return p in self.auto or p in self.pr_only or p.startswith(self.local)

    def say(self, name, branch, msg, **kw):
        """The one place a branch's outcome lands: set its state and record its result line."""
        if kw: _set(self.st, branch, **kw)
        if branch: self.reported.add(branch)
        self.results.append(f"{name} {branch}: {msg}" if name else f"{branch}: {msg}")
    # ---- gather
    def gather(self, only_repo, only_branch):
        ok_jobs, dropped, tstates = _ok_jobs(self.root), _dropped(self.root), _rd.train_states(self.root)
        for r in _ready_rows(self.root, self.cfg):
            if only_branch and r[1] != only_branch: continue
            if only_repo and os.path.realpath(r[7]) != os.path.realpath(only_repo): continue
            if r[1] in dropped or tstates.get(r[1]) == "merged": continue
            verdicts = [x for x in (r[3] + "," + r[4]).split(",") if x != "none"]
            if r[5] == "READY" or tstates.get(r[1]) == "empty" or (not verdicts and r[8] in ok_jobs and not r[8].startswith(OPERATIONAL)):   # test finished unaudited branches before spending review tokens; drop-only branches are dead
                approved = not _review_owner(self.root, r[8]) and (r[5] == "READY" or _review_none(self.root, r[8]) or _report_only_branch(r[7], r[1], requested=requested_files(_brief_text(self.root, _base_tid(r[8]))), brief=_brief_text(self.root, _base_tid(r[8]))))
                self.by_repo.setdefault(r[7], []).append((r[1], r[8], r[0], approved))
        self._reenter_resolved(ok_jobs, dropped)
        self._close_dead_waiting(dropped)
    def _listed(self, branch):
        return any(branch == it[0] for items in self.by_repo.values() for it in items)

    def _req_attempted(self, rid, brst):
        if brst.get("req_id") == rid: return True
        return any((self.root / d / f"{rid}.md").exists() or list((self.root / d).glob(f"{rid}-*.md"))
                   for d in ("queue", "taken", "done", "queue-merged", "queue-parked"))
    def _close_dead_waiting(self, dropped):
        """A waiting-resolver row that no gather lists and whose branch is gone, dropped or already on main gets a terminal state,
        so it stops holding a place in the queue of waits; a row that is still open stays as it is."""
        for branch, brst in list(self.st["branches"].items()):
            if brst.get("state") != "waiting-resolver" or self._listed(branch): continue
            repo = brst.get("repo", "")
            if not (repo and os.path.isdir(repo)): state, note = "gone", "repo not found"
            elif not git(repo, "rev-parse", "--verify", "-q", branch): state, note = "gone", "branch deleted"
            elif branch in dropped: state, note = "parked", "branch dropped"
            elif landing_state.is_ancestor(repo, branch, _main_ref(repo)): state, note = "merged", "already on main"
            else: continue
            _set(self.st, branch, state=state, note=f"waiting for a resolver ended: {note}")
            self.results.append(f"{os.path.basename(repo)} {branch}: {state} (waiting resolver ended: {note})")


    def _close_dead_waiting(self, dropped):
        """A waiting-resolver row that no gather lists and whose branch is gone, dropped or already on main gets a terminal state,
        so it stops holding a place in the queue of waits; a row that is still open stays as it is."""
        for branch, brst in list(self.st["branches"].items()):
            if brst.get("state") != "waiting-resolver" or self._listed(branch): continue
            repo = brst.get("repo", "")
            if not (repo and os.path.isdir(repo)): state, note = "gone", "repo not found"
            elif not git(repo, "rev-parse", "--verify", "-q", branch): state, note = "gone", "branch deleted"
            elif branch in dropped: state, note = "parked", "branch dropped"
            elif landing_state.is_ancestor(repo, branch, _main_ref(repo)): state, note = "merged", "already on main"
            else: continue
            _set(self.st, branch, state=state, note=f"waiting for a resolver ended: {note}")
            self.results.append(f"{os.path.basename(repo)} {branch}: {state} (waiting resolver ended: {note})")

    def _close_dead_waiting(self, dropped):
        """A waiting-resolver row that no gather lists and whose branch is gone, dropped or already on main gets a terminal state,
        so it stops holding a place in the queue of waits; a row that is still open stays as it is."""
        for branch, brst in list(self.st["branches"].items()):
            if brst.get("state") != "waiting-resolver" or self._listed(branch): continue
            repo = brst.get("repo", "")
            if not (repo and os.path.isdir(repo)): state, note = "gone", "repo not found"
            elif not git(repo, "rev-parse", "--verify", "-q", branch): state, note = "gone", "branch deleted"
            elif branch in dropped: state, note = "parked", "branch dropped"
            elif landing_state.is_ancestor(repo, branch, _main_ref(repo)): state, note = "merged", "already on main"
            else: continue
            _set(self.st, branch, state=state, note=f"waiting for a resolver ended: {note}")
            self.results.append(f"{os.path.basename(repo)} {branch}: {state} (waiting resolver ended: {note})")

    def _reenter_resolved(self, ok_jobs, dropped):
        """A resolving row whose resolver brief is already done must re-enter the train (or get a terminal state with the reason),
        even when its branch is no longer listed in LAND_READY/work/."""
        root = self.root
        for branch, brst in list(self.st["branches"].items()):
            req = brst.get("state") == "requirements-stale" and brst.get("res_kind") == "requirements" and bool(brst.get("res_id"))
            if brst.get("state") != "resolving" and not (brst.get("state") == "rv-conflict" and brst.get("res_id")) and not req: continue
            rid = brst.get("res_id", "")
            if not rid or not _brief_done(root, rid): continue
            repo = brst.get("repo")
            if not (repo and os.path.isdir(repo)):
                repo = next((r for r in restack.landing_repos(self.cfg, root)
                             if os.path.isdir(r) and git(r, "rev-parse", "--verify", "-q", branch)), "")
            if not repo:
                self.say("", branch, f"gone (resolver {rid} done; branch or repo not found)", state="gone", note=f"resolver {rid} done; branch/repo not found")
                continue
            name = pathlib.Path(repo).name
            job_tid = brst.get("job_tid") or (restack.tid(branch) if branch.startswith("lane/") else _base_tid(restack.tid(branch)))
            tid = _base_tid(job_tid)
            # the resolver's own output: the branch its job ran on (lane/res-<id>-swarm), or a -rs tip it left.
            # A resolver brief has review: none, so no verdict will ever make it READY: the parent's re-entry is its only consumer.
            resolv = next((c for c in (f"lane/{rid}-swarm", f"lane/{tid}-rs") if git(repo, "rev-parse", "--verify", "-q", c)), "")
            trainable = bool(resolv) and resolv not in dropped and not self._listed(resolv)
            def train_output():
                _set(self.st, resolv, parent=branch)
                self.by_repo.setdefault(repo, []).append((resolv, rid, name, not _review_owner(root, job_tid) and not _review_owner(root, rid)))
            if not git(repo, "rev-parse", "--verify", "-q", branch):
                if req:
                    self.say(name, branch, f"gone (requirements resolver {rid} done; parent branch deleted)", state="gone", note=f"requirements resolver {rid} done; parent branch deleted")
                    continue
                if trainable and branch not in dropped:   # never drop the family while the resolver's output can still land
                    self.say(name, branch, f"parked (branch deleted; resolver output {resolv} is trained)", state="parked", note=f"branch deleted; resolver {rid} output {resolv} is trained")
                    train_output()
                else:
                    self.say(name, branch, f"gone (resolver {rid} done; branch deleted)", state="gone", note=f"resolver {rid} done; branch deleted")
                continue
            if branch in dropped:
                self.say(name, branch, f"parked (resolver {rid} done; branch dropped)", state="parked", note=f"resolver {rid} done; branch dropped")
                continue
            if self._listed(branch): continue
            verdicts, changed = _rd.standing(repo, _main_ref(repo), branch, _base_tid(tid), root)
            land = "land" in verdicts
            if not (land or (not verdicts and not changed and (job_tid in ok_jobs or tid in ok_jobs))):
                if trainable and not req and not verdicts and not changed:   # no verdict exists and none is coming: land the resolver's output itself
                    self.say(name, branch, f"parked (resolver {rid} output {resolv} is trained)", state="parked", note=f"resolver {rid} done; parent not READY, its output {resolv} is trained")
                    train_output()
                else:
                    self.say(name, branch, f"parked (resolver {rid} done; branch is not READY)", state="parked",
                             note=f"resolver {rid} done; branch {_rd.CHANGED if changed and not verdicts else 'is not READY (no land verdict)'}")
                continue
            approved = not _review_owner(root, job_tid) and (land or _review_none(root, job_tid) or _report_only_branch(repo, branch, requested=requested_files(_brief_text(root, _base_tid(job_tid))), brief=_brief_text(root, _base_tid(job_tid))))
            self.by_repo.setdefault(repo, []).append((branch, job_tid, name, approved))
    # ---- order
    def order(self):
        st = self.st
        served = st.setdefault("repo_served", {})
        rpass = st.setdefault("repo_pass", {})
        pass_no = st["pass_seq"] = st.get("pass_seq", 0) + 1
        holds = _active_holds(self.cfg.get("hold", []), self.now)   # RCA Rule 6: a hold names its owner, why and until; an expired one lapses
        repos = []
        for repo, items in sorted(_rd.owned(self.by_repo).items(), key=lambda kv: _repo_key(kv[0], kv[1], pass_no, rpass, served, self.auto)):
            h = holds.get(os.path.realpath(repo))
            if h:
                self.results.append(f"{items[0][2]} held by {h['owner']}: {h['why']}; {len(items)} candidate(s) wait: {', '.join(it[0] for it in items)}")   # RCA Rule 5: name the hold, never drop it silently
                self.reported.update(it[0] for it in items)
                continue
            keep, hooks = [], _hook_files(repo)
            for it in items:
                bh = _hold_for(holds, repo, it[0]) or _live_hook_hold(self.root, repo, it[0], files=hooks)
                if bh:
                    self.say(it[2], it[0], f"held branch {bh.get('branch') or it[0]} by {bh['owner']}: {bh['why']}; candidate waits")
                else:
                    keep.append(it)
            if not keep: continue
            if len(keep) != len(items): self.by_repo[repo] = keep
            repos.append(repo)
        return repos
    def _repo(self, repo):
        """This repo's queues, set up the first time a phase serves it (None: nothing left to do there)."""
        if repo in self.runs: return self.runs[repo]
        st, items = self.st, self.by_repo[repo]
        st["serve_seq"] = st.get("serve_seq", 0) + 1
        st["repo_served"][repo] = st["serve_seq"]
        st["repo_pass"][repo] = st["pass_seq"]
        name = items[0][2]
        blocked = _undo_blocklist(self.root, repo)   # a branch on the operator's undo list never merges
        if blocked:
            for it in items:
                if is_blocked_undo(it[0], blocked):
                    self.say(name, it[0], "refused (undo-839)", state="refused-undo", note="undo-839")
            items = [it for it in items if not is_blocked_undo(it[0], blocked)]
        refused = []
        for it in items:
            bad, why = _rej.rejected(self.root, repo, it[0])
            if bad:
                self.say(name, it[0], f"refused (rejected: {why})", state="refused-reject", note="rejected work")
                refused.append(it)
        items = [it for it in items if it not in refused]
        self.runs[repo] = None
        if not items: return None
        _prep_repo(repo)
        # a repo the train may not merge, with an origin, gets its train branch off origin (PR-only, listed or not)
        is_pr = os.path.realpath(repo) not in self.auto and bool(_upstream(repo))
        base_ref = _upstream(repo) if is_pr else _main_ref(repo)
        if not base_ref:
            for it in items: self.say(it[2], it[0], "refused (no main)")
            return None
        # within READY and within unreviewed: longest untried first (a branch that keeps failing must not starve the rest), then clean merges;
        # a never-tried branch is older first so conflicting READY work that has waited for hours is not buried behind every clean new branch,
        # and a branch already resolving (a resolver re-queue) never displaces never-tried READY work: it sorts last
        def item_key(it):
            br, v = it[0], st["branches"].get(it[0], {}) or {}
            if v.get("state") == "main-moved": return (-1, 0, br)   # main moved at its last merge: closest to landing, before new work
            tried = v.get("tried", 0) or 0
            requeue = v.get("state") in ("resolving", "rv-conflict") and v.get("res_id")
            if v.get("state") == "waiting-resolver": return (2, v.get("since") or 0, br)   # a waiting conflict takes the free slot oldest first
            if requeue or tried:
                return (3 if requeue else 1, tried, _conflict_count(repo, base_ref, br, _fork(repo, br, base_ref) if is_pr else None), br)
            age = git(repo, "log", "-1", "--format=%ct", br) or "0"
            try: age = int(age)
            except ValueError: age = 0
            return (0, age, br)
        items = sorted(items, key=item_key)
        self.runs[repo] = run = types.SimpleNamespace(
            repo=repo, name=name, is_pr=is_pr, base_ref=base_ref, wt=self.root / "work" / f"train-{name}", count=0, passed=[], green=set(),
            approved=[x for x in items if x[3]], untested=[x for x in items if not x[3]])
        return run
    # ---- pick
    def _main_moved(self, item):
        """Main advanced while this branch was being tested at its last merge: it is served before new work."""
        return self.st["branches"].get(item[0], {}).get("state") == "main-moved"
    def _proven(self, repo, item):
        """Approved, and its present tip was tested green on the present main: merging it waits for no test."""
        branch, job_tid, _, approved = item
        v = self.st["branches"].get(branch, {})
        if not (approved and v.get("tested") and self.is_auto(repo)): return False
        ref = v["candidate"] if v.get("candidate") and git(repo, "rev-parse", "--verify", "-q", v["candidate"]) else branch
        return (v["tested"] == git(repo, "rev-parse", ref) and v.get("base") == git(repo, "rev-parse", _main_ref(repo))
                and not _review_branches(repo, self.root, job_tid))
    def run(self):
        repos = self.order()
        deadline = self.deadline = time.monotonic() + float(self.cfg.get("pass_budget_s", 600))
        for repo in repos:   # proven work first, in every repo the pass has time for
            if self.runs and time.monotonic() >= deadline: break
            for item in [x for x in self.by_repo[repo] if self._proven(repo, x)]:
                run = self._repo(repo)
                if run and item in run.approved and run.count < self.per_tick and self._proven(repo, item):
                    run.approved.remove(item)
                    self.branch(run, item)
        for repo in repos:   # then the other approved work
            held = any(x[3] and self._main_moved(x) for x in self.by_repo[repo])   # a main-moved branch waits for no budget: it is closest to landing
            if not held and time.monotonic() >= deadline and all(self._proven(repo, x) for x in self.by_repo[repo] if x[3]): continue   # a slow repo never delays another repo's stack test
            run = self._repo(repo) if any(x[3] for x in self.by_repo[repo]) else None
            if not run or not run.approved: continue
            if self.is_auto(repo):
                run.passed, run.green = _batch_green(self.root, repo, run.wt, run.base_ref, self.st, run.approved, self.per_tick - run.count, self.tests, run.name, deadline)
            run.approved.sort(key=lambda x: run.passed.index(x[0]) if x[0] in run.passed else len(run.passed))   # stack order, so each merge gives a tree already tested
            while run.approved and run.count < self.per_tick:
                if run.count and time.monotonic() >= deadline and not self._main_moved(run.approved[0]) and run.approved[0][0] not in run.passed: break
                self.branch(run, run.approved.pop(0))
        for repo in repos:   # then the untested; each repo's first one always runs, so approved work cannot starve them
            if any(x[3] and self._main_moved(x) for x in self.by_repo[repo]): continue   # a main-moved branch goes before new work, next pass
            run = self._repo(repo) if any(not x[3] for x in self.by_repo[repo]) else None
            if not run: continue
            limit, first = max(self.per_tick, run.count + 1), run.count
            while run.untested and run.count < limit:
                if self.tested_any and time.monotonic() >= deadline and run.count > first: break
                self.tested_any = True
                self.branch(run, run.untested.pop(0))
        self.account()
    # ---- one branch
    def branch(self, run, item):
        branch, job_tid, _, approved = item
        repo, name = run.repo, run.name
        if _landed_skip(self.root, repo, run.base_ref, branch, job_tid):
            if branch in proof.landed_set(self.root):
                ok, how = _proof(self.root, repo, branch, run.base_ref)
                if not ok:
                    proof.log_no_landed(self.root, branch, how)   # stale landed-ledger rows never hide unmerged work
                else:
                    self.say(name, branch, "already landed", state="")
                    return
            else:
                self.say(name, branch, "already landed", state="")
                return
        b = types.SimpleNamespace(run=run, repo=repo, name=name, branch=branch, job_tid=job_tid, tid=_base_tid(job_tid), approved=approved,
                                  main=run.base_ref, is_pr=run.is_pr, wt=run.wt)
        b.ids = dict(repo=str(repo), tid=b.tid, job_tid=job_tid)
        b.brst = self.st["branches"].setdefault(branch, {})
        b.retried = False
        while True:
            for step in (self.resolve_state, self.skip_unchanged, self.stale_base, self.bring_up_to_date, self.gates, self.test, self.land):
                r = step(b)
                if r:
                    if r == "rebuild": break   # main moved at the merge: rebuild on the new main and test that tree again, same pass
                    return
            else:
                return
            b.run.count -= 1   # the rebuild's stale_base counts the branch again: one branch, one slot
            b.retried = True   # one rebuild only: a second move in the same pass is refused as main-moved
    def account(self):
        """Every eligible branch still unaccounted this pass gets a waiting line with its reason."""
        over = time.monotonic() >= getattr(self, "deadline", 0)
        for repo, items in self.by_repo.items():
            run = self.runs.get(repo)
            pending = [x[0] for x in (run.approved + run.untested)] if run else []
            for it in items:
                branch, name = it[0], it[2]
                if branch in self.reported: continue
                if run is None:
                    why = "pass budget reached" if over else "repository not served"
                elif branch in pending:
                    ahead = pending.index(branch)
                    why = f"pass budget reached; {ahead + 1} waiting" if over else f"per-tick limit; {ahead + 1} waiting"
                else:
                    why = "pass budget reached" if over else "not reached this pass"
                self.say(name, branch, f"waiting ({why})")
    def resolve_state(self, b):
        """Which ref this pass works on: the branch, its tested candidate or its resolver's output (True: still waiting)."""
        st, repo, branch = self.st, b.repo, b.branch
        if b.brst.get("state") == "waiting-resolver":
            if self.cfg.get("one_resolver_per_repo", True) and _resolver_live(self.root, repo, b.name, files=_note_files(b.brst)):
                self.say(b.name, branch, "waiting (repo resolver busy)")
                return True
            b.brst["state"] = ""; b.brst.pop("note", None)
        brst = b.brst
        b.source = brst["candidate"] if brst.get("candidate") and git(repo, "rev-parse", "--verify", "-q", brst["candidate"]) else branch
        b.candidate = branch
        b.rv_resolve = brst.get("state") == "rv-conflict" and bool(brst.get("res_id"))
        b.req_resolve = brst.get("state") == "requirements-stale" and brst.get("res_kind") == "requirements" and bool(brst.get("res_id"))
        resolving = brst.get("state") == "resolving" or b.rv_resolve or b.req_resolve
        b.from_resolver = False
        if resolving:
            rid = brst.get("res_id", "")
            cur = ",".join(sha for _, sha in _review_branches(repo, self.root, b.job_tid)) if b.rv_resolve else None
            if b.rv_resolve and not cur:   # every review branch it was bought for is gone (dropped): nothing left to resolve
                _set(st, branch, state="", res_id=None, attempts=0)
                b.brst = st["branches"].setdefault(branch, {})
                b.rv_resolve = resolving = False
            elif not rid or not _brief_done(self.root, rid):
                self.say(b.name, branch, f"waiting (requirements row {rid})" if b.req_resolve else f"resolving ({rid})")
                return True
        if resolving:
            for rb in [f"lane/{rid}-swarm"] + ([f"lane/{b.tid}-rs"] if rid.startswith("rb-") else []):
                if git(repo, "rev-parse", "--verify", "-q", rb):
                    b.candidate, b.from_resolver = rb, True
                    break
            if b.req_resolve and b.from_resolver:
                base = brst.get("req_base") or b.source
                files = git(repo, "diff", "--no-renames", "--name-only", base, b.candidate).splitlines()
                bad = [f for f in files if f != "REQUIREMENTS.md"]
                if bad:
                    self.say(b.name, branch, "refused REQUIREMENTS.md resolver changed files beyond REQUIREMENTS.md: " + ", ".join(bad)[:120] + " (needs a new review)",
                             state="requirements-stale", res_id=None, res_kind=None, req_id=rid,
                             note="refused: resolver diff not REQUIREMENTS.md-only; needs a new review: " + ", ".join(bad)[:200])
                    return True
        else:
            b.candidate = b.source

    def skip_unchanged(self, b):
        """Nothing to do when the branch, main and reviews are as last time, or a park or stale-base answer still holds."""
        st, repo, branch, brst, main = self.st, b.repo, b.branch, b.brst, b.main
        b.reviews = _review_branches(repo, self.root, b.job_tid) if b.approved and not (b.rv_resolve and b.from_resolver) else []
        b.rvkey = brst.get("rv", "") if b.rv_resolve and b.from_resolver else ",".join(sha for _, sha in b.reviews)
        b.sha_main = git(repo, "rev-parse", main)
        b.cand_sha = git(repo, "rev-parse", b.candidate)
        b.loc = git(repo, "rev-parse", _main_ref(repo)) if b.is_pr else b.sha_main   # run.py train_tested compares "main" to the local tip
        b.pair = [b.cand_sha, b.sha_main]
        b.fork = _fork(repo, b.candidate, main) if b.is_pr else main
        b.mbase = b.fork if b.is_pr else None
        if brst.get("state") in ("NEEDS-OWNER", "parked"):
            if brst.get("conflict_pair") == b.pair:
                self.say(b.name, branch, "parked on the same main and branch")
                return True
            old, new = brst.get("conflict_hash", ""), _conflict_hash(repo, main, b.candidate, b.mbase)
            if old == new or old and not old.startswith("2:"):   # a hash in the old formula is re-based, not retried
                brst["conflict_pair"], brst["conflict_hash"] = b.pair, new
                self.say(b.name, branch, "parked on the same conflict")
                return True
            _set(st, branch, state="", attempts=0)   # main/branch moved: retry, one resolve per conflict
            brst = b.brst = st["branches"].setdefault(branch, {})
        # same branch and same main: do not rewrite lane/<id>-train or re-run its tests (a failed
        # test is retried only once main or the branch moves, or after RED_TTL; a tested owner-PR branch stays stable)
        stable = brst.get("state") in ("test-failed", "rv-conflict", "empty", "test-timeout") or (brst.get("state") == "tested" and (not b.approved or not self.is_auto(repo)))
        if _box_gap(brst.get("note", "")) or brst.get("state") == "test-failed" and "(host)" not in brst.get("note", ""):
            stable = False   # a failure the host never confirmed is no test result
        ttl = RED_TTL if brst.get("state") == "test-failed" else TIMEOUT_TTL
        if brst.get("state") in ("test-failed", "test-timeout") and self.now - brst.setdefault("failed_at", self.now) >= ttl: stable = False
        if brst.get("state") == "rv-conflict" and _report_only_rv_conflict(brst.get("note", "")): stable = False
        if brst.get("state") == "rv-conflict" and brst.get("res_id"): stable = False
        if stable and brst.get("src") == b.cand_sha and brst.get("base", brst.get("main")) == b.sha_main and brst.get("rv", "") == b.rvkey:
            brst["main"] = b.loc
            self.say(b.name, branch, f"{brst['state']} on the same main and branch")
            return True
        if brst.get("state") == "resolving" and brst.get("res_pair") == b.pair:
            _park(st, repo, b.sha_main, branch, b.source, b.is_pr, int(brst.get("attempts", 1)), b.name, brst.get("res_hash"))
            self.say(b.name, branch, "parked (conflict after 1 resolve; retries when the conflict changes)")
            return True
        if brst.get("state") == "stale-base":
            if brst.get("stale_pair") == b.pair:
                self.stats["cached"] += 1
                live = restack.conflict_live_briefs(self.root, b.candidate)
                if live:
                    self.stats["folded"] += 1
                self.say(b.name, branch, f"stale-base cached ({brst.get('note', '')})" + (f" folded into {live[0][0]}" if live else ""))
                return True
            brst.pop("stale_pair", None); brst.pop("stale_bid", None)
            brst["state"] = ""; brst["note"] = ""

    def stale_base(self, b):
        """Counts the try; a branch that would delete much of a file main still has is sent to one rebase brief instead."""
        st, root, repo, branch, candidate, brst = self.st, self.root, b.repo, b.branch, b.candidate, b.brst
        b.run.count += 1
        st["tries"] = brst["tried"] = st.get("tries", 0) + 1
        s = _stale_base(repo, b.fork, candidate)
        if not s: return False
        _set(st, branch, state="stale-base", note=s, stale_pair=b.pair)
        common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if st.get("dropped_rb", {}).get(os.path.realpath(common) + "\0" + candidate) == b.cand_sha:
            self.stats["folded"] += 1
            self.say(b.name, branch, f"stale-base rebase already closed at {b.cand_sha[:12]}")
            return True
        live = restack.conflict_live_briefs(root, candidate)
        if live:
            self.stats["folded"] += 1
            self.say(b.name, branch, f"refused stale-base ({s}) folded into {live[0][0]}", stale_bid=live[0][0])
            return True
        bid = f"rb-{b.name}-{restack.tid(candidate)}"
        if (root / "queue-merged" / f"{bid}.md").exists():
            bid = f"{bid}-{(b.cand_sha or b.sha_main)[:6]}"
        if _dropped_landed(root, bid):
            self.stats["cached"] += 1   # dropped as landed: never re-create the same resolver id
            self.say(b.name, branch, f"refused stale-base ({s}) resolver {bid} dropped as landed")
            return True
        spent = _rd.rebase_spent(root, candidate)   # one rebase per branch (queued, running or already ran)
        if not spent and not any((root / d / f"{bid}.md").exists() for d in ("queue", "taken", "queue-merged")):
            tid = restack.tid(branch)
            _enqueue(root, bid, _rebase_fresh_brief(repo, candidate, b.main, s, b.mbase, history.brief_owner(tid, _brief_text(root, tid)),
                                                    "owner" if _review_owner(self.root, b.tid) else "none"))
            self.stats["spawned"] += 1
            self.say(b.name, branch, f"refused stale-base ({s}) queued {bid}", stale_bid=bid)
        else:
            self.stats["folded"] += 1
            self.say(b.name, branch, f"refused stale-base ({s}) folded into {bid}", stale_bid=bid)
        return True

    def bring_up_to_date(self, b):
        """Put the candidate on the train branch over main: merge or rebase, replaying recorded conflict resolutions."""
        repo, wt, main, candidate = b.repo, b.wt, b.main, b.candidate
        err = _worktree(repo, wt, main, candidate)
        if err:
            self.say(b.name, b.branch, f"refused {err}")
            return True
        b.train = train = f"lane/{b.tid}-train"
        rc, o = _g(wt, "checkout", "-q", "-B", train, candidate)
        if rc:
            self.say(b.name, b.branch, f"checkout failed {o[-60:]}")
            return True
        # a rebase drops merge commits with the resolutions in them: such a branch is used as it is when it holds main, else main is merged in
        joins = bool(git(repo, "rev-list", "--merges", "-n1", f"{b.fork}..{candidate}")) and (not b.is_pr or _g(repo, "merge-base", "--is-ancestor", b.fork, main)[0] == 0)
        if joins: rc = 0 if _g(repo, "merge-base", "--is-ancestor", main, candidate)[0] == 0 else _g(wt, "merge", "--no-ff", "-q", "-m", f"Merge {main} into {train}", main)[0]
        else: rc, o = _g(wt, "rebase", *(("--onto", main, b.fork) if b.is_pr else (main,)))
        rr, seen = 0, set()
        while rc:   # rerere: replay a recorded resolution, continue, until the rebase finishes or a real conflict stays
            _g(wt, "rerere")
            if git(wt, "diff", "--name-only", "--diff-filter=U"):
                break
            head = git(wt, "rev-parse", "HEAD")
            if not head or head in seen: break   # continue keeps failing (hook, signing, ...): fall back, do not loop
            seen.add(head)
            rr += 1
            rc, _ = _g(wt, "commit", "-q", "--no-edit") if joins else _g(wt, "-c", "core.editor=true", "rebase", "--continue")
        b.rr = rr
        if rc: return self.conflict(b, joins)

    def conflict(self, b, joins):
        """A real conflict: one resolve per conflict, else park."""
        st, root, repo, wt, main, branch, candidate, brst, rr = self.st, self.root, b.repo, b.wt, b.main, b.branch, b.candidate, b.brst, b.rr
        files = git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
        hunks = _conflict_text(wt, files)
        _g(wt, "merge" if joins else "rebase", "--abort")
        attempts = int(brst.get("attempts", 0)) + 1
        note = f"conflict{'' if not rr else f' ({rr} rerere-resolved)'}: " + ",".join(files)
        chash = _conflict_hash(repo, b.sha_main, candidate, b.mbase)
        tag = f" ({rr} rerere-resolved)" if rr else ""
        asked = dict(state="resolving", attempts=attempts, note=note, conflict=True, conflict_pair=b.pair, res_pair=b.pair, res_hash=chash, **b.ids)
        if attempts > 1:
            _park(st, repo, b.sha_main, branch, b.source, b.is_pr, attempts, b.name, brst.get("res_hash") if candidate != b.source else None)
            self.say(b.name, branch, "parked (conflict after 1 resolve; retries when the conflict changes)")
            return True
        rid = _resolver_id(b.tid)
        live = restack.conflict_live_briefs(root, candidate)
        if not live and b.is_pr and _had_brief(root, rid):   # origin moving must not buy a second resolve
            _park(st, repo, b.sha_main, branch, b.source, b.is_pr, attempts, b.name)
            self.say(b.name, branch, "parked (its one resolve has run)")
        elif live:
            self.stats["folded"] += 1
            self.say(b.name, branch, f"conflict -> folded into {live[0][0]}" + tag, res_id=live[0][0], **asked)
        elif not self.is_landing(repo):   # never buy a resolve for a repo the train does not land; the owner resolves it
            self.say(b.name, branch, "parked (conflict in a repo the train does not land)", state="parked", attempts=attempts, owner=b.name,
                     note="conflict in a repo the train does not land", conflict_pair=b.pair, conflict_hash=chash, **b.ids)
        elif self.cfg.get("one_resolver_per_repo", True) and _resolver_live(root, repo, b.name, queued=True, files=files):
            self.say(b.name, branch, "waiting (repo resolver busy)", state="waiting-resolver", attempts=int(brst.get("attempts", 0)), note=note, since=brst.get("since") or self.now, **b.ids)
        else:
            created = _queue_resolve(root, wt, b.tid, candidate, rid, files, hunks, _task_text(root, b.tid), _main_intent(repo, main, candidate, files),
                                     attempts, False, _how(repo, candidate, main, b.mbase) if b.mbase else "",
                                     review="owner" if _review_owner(self.root, b.tid) else "none")
            self.stats["spawned" if created is not False else "folded"] += 1
            self.say(b.name, branch, f"conflict -> resolving {rid}" + tag, res_id=rid, **asked)
        return True

    def gates(self, b):
        """The train tree must hold the lane's commits, match a plain merge and take the review's fixes, and change something."""
        st, repo, wt, main, branch, candidate, train = self.st, b.repo, b.wt, b.main, b.branch, b.candidate, b.train
        if not _train_has_lane_commits(repo, main, train, candidate, b.fork):
            if git(repo, "rev-parse", "--verify", "-q", train):
                _g(wt, "checkout", "-q", "--detach", main)
                _g(repo, "branch", "-D", train)
            self.say(b.name, branch, "train branch holds none of the lane branch's commits (blocked, not an owner PR)", state="empty", train=train,
                     sha=git(repo, "rev-parse", main), src=git(repo, "rev-parse", candidate), main=b.loc, base=b.sha_main, rv=b.rvkey,
                     note="train branch holds none of the lane branch's commits")
            b.run.count -= 1
            return True
        refs, asked, brief = _review_refs(repo, self.root, b.job_tid), requested_files(_brief_text(self.root, b.tid)), _brief_text(self.root, b.tid)
        has_code = lambda tip: any(not REPORT_FILE.search(f) for f in git(repo, "diff", "--no-renames", "--name-only", f"{candidate}...{tip}").splitlines())
        if _report_only_branch(repo, train, main, asked, brief) and not any(has_code(tip) for _br, tip, *_ in refs): return self.report_only(b)
        b.src = git(repo, "rev-parse", candidate)
        brst = b.brst
        if why := _tree_gate(repo, b.sha_main, candidate, train, b.mbase, exclude_work=os.path.realpath(repo) == os.path.realpath(self.root)):   # before the review fixes, which are meant to differ
            _park(st, repo, b.sha_main, branch, b.source, b.is_pr, int(brst.get("attempts", 0)), b.name, brst.get("res_hash") if candidate != b.source else None)   # on the branch: a refused resolver output is not bought again
            self.say(b.name, branch, f"refused {why[:400]}", res_id=None, train=train, src=b.src, note="refused: " + why[:600], **b.ids)
            return True
        if why := _take_review_commits(repo, wt, b.reviews, candidate, main, branch, refs): return self.review_conflict(b, why)
        if _report_only_branch(repo, train, main, asked, brief): return self.report_only(b)   # the review branch held code, but none of it was taken
        if why := _drop_swarm_work(self.root, repo, wt, train, b.tid):
            self.say(b.name, branch, f"refused {why}", train=train, src=b.src, note="refused: " + why, **b.ids); return True
        dropped, why = _drop_job_reports(repo, wt, main, train, asked)
        if why:
            self.say(b.name, branch, f"refused {why}", train=train, src=b.src, note="refused: " + why, **b.ids); return True
        if dropped:
            self.say(b.name, branch, "job report files kept off main: " + ", ".join(dropped), train=train, src=b.src)
        if history.requirements_stale(repo, b.sha_main, train):
            rid = _req_id(b.tid)
            if not b.from_resolver and not self._req_attempted(rid, brst):
                created = _queue_req_resolve(self.root, wt, b.tid, branch, rid, _task_text(self.root, b.tid), False,
                                             review="owner" if _review_owner(self.root, b.tid) else "none")
                self.stats["spawned" if created is not False else "folded"] += 1
                self.say(b.name, branch, f"refused REQUIREMENTS.md stale -> resolving {rid}", state="requirements-stale",
                         train=train, src=b.src, main=b.loc, base=b.sha_main, rv=b.rvkey, res_id=rid, res_kind="requirements",
                         req_id=rid, req_base=b.src, note="refused: REQUIREMENTS.md not updated in the branch", **b.ids)
            else:
                note = brst.get("note") if "new review" in brst.get("note", "") else "refused: REQUIREMENTS.md not updated in the branch"
                self.say(b.name, branch, "refused REQUIREMENTS.md stale (update the row in the branch)", state="requirements-stale",
                         train=train, src=b.src, main=b.loc, base=b.sha_main, rv=b.rvkey, res_id=None, res_kind=None, req_id=rid, note=note, **b.ids)
            return True
        branch_base = git(repo, "merge-base", main, branch)
        ahead = int(git(repo, "rev-list", "--count", f"{branch_base}..{branch}") or 0) if branch_base else 0
        # commits that add up to no change (their content is already on main): merging them only moves main, and every other branch is retested
        if ahead == 0 or _g(wt, "diff", "--quiet", b.sha_main, train)[0] == 0:
            self.say(b.name, branch, "no change against main (not landed)", state="empty", train=train, sha=git(repo, "rev-parse", train), src=b.src,
                     main=b.loc, base=b.sha_main, rv=b.rvkey, note="no change against main")
            b.run.count -= 1   # nothing was tested: the slot goes to the next branch
            return True
        if self.is_auto(repo) and (gap := _visual_proof_gap(repo, train, main, self.root, (b.tid, b.job_tid))):
            owner = _repo_owner(repo)
            self.say(b.name, branch, f"refused auto-merge, handed to {owner}: rendered proof missing ({gap})", state="visual-proof",
                     train=train, src=b.src, main=b.loc, base=b.sha_main, rv=b.rvkey, owner=owner, note="missing rendered proof: " + gap, **b.ids)
            b.run.count -= 1
            return True

    def report_only(self, b):
        """Report files are never merged: say so and give the slot to the next branch."""
        repo, wt, main, branch, candidate, train = b.repo, b.wt, b.main, b.branch, b.candidate, b.train
        _g(wt, "checkout", "-q", "--detach", main)
        _g(repo, "branch", "-D", train)
        self.say(b.name, branch, "report-only (report files are never merged)", state="report-only", train=train,
                 sha=git(repo, "rev-parse", main), src=git(repo, "rev-parse", candidate), main=b.loc, base=b.sha_main, rv=b.rvkey,
                 note="report files are never merged")
        b.run.count -= 1
        return True

    def review_conflict(self, b, why):
        """The review's fix commits do not apply: resolve once, else park."""
        root, repo, branch, candidate, brst = self.root, b.repo, b.branch, b.candidate, b.brst
        attempts = int(brst.get("attempts", 0)) + 1
        held = dict(train=b.train, src=b.src, main=b.loc, base=b.sha_main, rv=b.rvkey, note=why, **b.ids)
        park = lambda: dict(state="parked", attempts=attempts, owner=b.name, conflict_pair=b.pair, conflict_hash=_conflict_hash(repo, b.sha_main, candidate, b.mbase), **b.ids)
        if not _rv_conflict_needs_resolve(why):
            self.say(b.name, branch, f"blocked {why}", state="rv-conflict", res_id=None, **held)
        elif attempts > 1:
            self.say(b.name, branch, "parked (review conflict after 1 resolve)", res_id=None, note="review conflict after 1 resolve: " + why[:120], **park())
        elif not self.is_landing(repo):   # never buy a resolve for a repo the train does not land; the owner resolves it
            self.say(b.name, branch, "parked (review conflict in a repo the train does not land)", note="review conflict in a repo the train does not land: " + why[:120], **park())
        elif self.cfg.get("one_resolver_per_repo", True) and _resolver_live(root, repo, b.name, queued=True):
            self.say(b.name, branch, "waiting (repo resolver busy)", state="waiting-resolver", attempts=int(brst.get("attempts", 0)), since=brst.get("since") or self.now, **held)
        else:
            rid = _resolver_id(b.tid)
            created = _queue_rv_resolve(root, b.wt, b.tid, branch, candidate, rid, why, b.reviews, _task_text(root, b.tid), attempts, False,
                                        review="owner" if _review_owner(self.root, b.tid) else "none")
            self.stats["spawned" if created is not False else "folded"] += 1
            self.say(b.name, branch, f"blocked {why} -> resolving {rid}", state="rv-conflict", res_id=rid, attempts=attempts, **held)
        return True

    def test(self, b):
        """Test the train tree; a tree already tested green (the batch stack, or this branch on this main) is not tested again."""
        repo, wt, branch, train, brst = b.repo, b.wt, b.branch, b.train, b.brst
        b.tcmd = tcmd = _tests_for(repo, wt, b.sha_main, train, self.tests, b.name)   # a sha: a test box has no origin/<default>
        tree = git(repo, "rev-parse", f"{train}^{{tree}}")
        proven = brst.get("tested") == b.src and (brst.get("base") == b.sha_main and git(repo, "rev-parse", f"{brst.get('sha')}^{{tree}}") == tree
            or not self.is_auto(repo) and brst.get("rv", "") == b.rvkey and _moved_elsewhere(repo, b.src, brst.get("base"), b.sha_main))   # an owner PR: main moved only in other files
        if tree in b.run.green or proven: ok, tail = True, ""
        else:
            b.run.passed = []   # off the stack: the rest need their own tests, inside the pass budget
            ok, tail = _run_tests(tcmd, wt)
        b.sha = git(repo, "rev-parse", train)
        b.tag = f" ({b.rr} rerere-resolved)" if b.rr else ""
        where = dict(rv=b.rvkey, train=train, sha=b.sha, src=b.src, main=b.loc, base=b.sha_main)
        if ok is None:
            self.say(b.name, branch, f"not tested {tail}", state="test-timeout", tested="", failed_at=self.now, note=f"NOT TESTED `{tcmd}`: {tail}{b.tag}", **where)
            return True
        if not ok:
            note = f"FAIL `{tcmd}`: {tail}{b.tag}"
            self.say(b.name, branch, f"blocked test {note}", state="test-failed", tested="", failed_at=self.now, note=note, **where)
            return True
        cand_tid = b.candidate.removeprefix("lane/").removesuffix("-swarm") if b.candidate.startswith("lane/") else b.tid
        _set(self.st, branch, state="tested", tested=b.src, repo=str(repo), tid=b.tid, candidate=b.candidate, review_tid=cand_tid, note="test pass" + b.tag, **where)

    def land(self, b):
        """Merge an approved branch of an auto repo into main with --no-ff; anything else stays tested."""
        repo, wt, main, branch, train, sha, tag = b.repo, b.wt, b.main, b.branch, b.train, b.sha, b.tag
        if _review_owner(self.root, b.job_tid) or _review_owner(self.root, b.tid):
            return self.say(b.name, branch, f"tested, waits for its owner ({train})", note="waits for its owner")
        if not b.approved:
            return self.say(b.name, branch, f"tested, awaiting review ({train})")
        if not self.is_auto(repo):
            return self.say(b.name, branch, f"tested, ready for owner PR ({train}{f' off {main}' if b.is_pr else ''}){tag}")
        mwt = _main_worktree(repo, main)
        borrowed = mwt is None
        if borrowed:
            rc, o = _g(wt, "checkout", "-q", main)
            if rc:
                return self.say(b.name, branch, f"merge failed (checkout {main}: {o[-60:]})", state="merge-failed", train=train, sha=sha, note="checkout main: " + o[-80:])
            mwt = wt
        try:
            return self.merge(b, mwt)
        finally:   # a borrowed main checkout is released so the train worktree never holds main
            if borrowed:
                _g(wt, "checkout", "-q", "--detach")

    def merge(self, b, mwt):
        repo, main, branch, train, sha = b.repo, b.main, b.branch, b.train, b.sha
        changed = git(b.wt, "diff", "--name-only", f"{main}..{train}").splitlines()
        overlap = sorted(set(changed) & _dirty_tracked(mwt))
        failed = dict(state="merge-failed", train=train, sha=sha)
        if overlap:
            return self.say(b.name, branch, f"refused merge (dirty tracked overlap: {', '.join(overlap)})", state="dirty-overlap", train=train, sha=sha, note="tracked dirty: " + ",".join(overlap))
        if git(repo, "rev-parse", main) != b.sha_main:
            deadline = getattr(self, "deadline", None)
            if getattr(b, "retried", False) or (deadline is not None and time.monotonic() >= deadline):
                return self.say(b.name, branch, "refused merge (main moved during run)", state="main-moved", train=train, sha=sha, note="main moved during run")
            return "rebuild"   # rebuild the tree on the new main and test it again, in this same pass
        if gone := _dropped(self.root) & {branch, b.candidate}:   # drops and holds read at the start of the pass are minutes old by now
            return self.say(b.name, branch, f"dropped during the pass ({', '.join(sorted(gone))}), not merged", state="dropped", note="closed by swarm drop during the pass")
        holds = _active_holds((_ROUTING_LOAD().get("landing") or {}).get("hold", []), time.time())
        h = _hold_for(holds, repo, branch) or (b.candidate != branch and _hold_for(holds, repo, b.candidate)) or _live_hook_hold(self.root, repo, branch, main, train)
        if h:
            return self.say(b.name, branch, f"held branch {h.get('branch') or branch} by {h['owner']} during the pass: {h['why']}, not merged")
        msg = f"Merge {branch}\n\nTested: {' '.join(b.tcmd.split())} pass\n{TRAILER}"
        rc, o = _g(mwt, "merge", "--no-ff", "-q", "-m", msg, train)
        if rc:
            _g(mwt, "merge", "--abort")
            return self.say(b.name, branch, f"merge failed {o[-80:]}", note=o[-120:], **failed)
        if _g(repo, "merge-base", "--is-ancestor", sha, main)[0] != 0:
            return self.say(b.name, branch, f"merge failed (tip not ancestor of {main})", note="merged tip not ancestor of " + main, **failed)
        self.tidy(b)

    def tidy(self, b):
        """Record the merge (saved first: the proof reads this row, and a pass cut short must not forget a merge), then reap."""
        st, root, repo, main, branch, sha = self.st, self.root, b.repo, b.main, b.branch, b.sha
        msha = git(repo, "rev-parse", "--short", main)
        _set(st, branch, state="merged", train=b.train, sha=msha, note="merged" + b.tag)
        _save(root, st)
        try:   # also record the landing atomically in the unified task table; never blocks a merge
            task_store.land_task(_DB_PATH(root), b.job_tid, source_sha=sha, landed_sha=git(repo, "rev-parse", main), branch=branch)
        except Exception:
            pass
        if not _append_landed(root, branch, repo, sha, main): _set(st, branch, note="merged; no-change, not landed" + b.tag)
        if b.brst.get("parent"):
            _set(st, b.brst["parent"], state="merged", note=f"resolver output {branch} landed")
        if branch not in st["merged_today"]["branches"]:
            st["merged_today"]["branches"].append(branch)
        try:   # the moment a branch is merged: drop its (and its resolver's) clean idle worktree, branch kept
            _TIDY_REAP(repo, [branch] + ([b.candidate] if b.candidate and b.candidate != branch else []), root=root)
        except Exception:
            pass
        self.say(b.name, branch, f"merged {msha} ({b.train}){b.tag}")

    # ---- end of pass
    def finish(self):
        root, st, results, stats = self.root, self.st, self.results, self.stats
        st["updated"] = self.now
        st["last_pass"] = stats
        _save(root, st)
        _write_landing(root, results)
        if any(": merged " in r for r in results):   # the merge is final and on disk: archive what it proved
            try:
                _ARCHIVE(root, {r.split(": merged ")[0].split()[-1] for r in results if ": merged " in r})
            except Exception:
                pass
        _sandbox_drain()
        tail = f"briefs spawned {stats['spawned']}, briefs folded {stats['folded']}, briefs cached {stats['cached']}"
        return (f"train: {len(results)} branches; " + "; ".join(results) if results else "train: nothing READY") + f" [{tail}]"

def run_pass(root, cfg=None, now=None, only_repo=None, only_branch=None):
    now = time.time() if now is None else now
    if cfg is None: cfg = _ROUTING_LOAD().get("landing", {})
    cfg = cfg if isinstance(cfg, dict) else {}
    p = Pass(root, cfg, now)
    _refresh_tested(root, p.st, only_repo, only_branch)
    p.gather(only_repo, only_branch)
    p.run()
    return p.finish()
