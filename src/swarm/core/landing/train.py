"""The landing pass, the one path that merges lane branches: gather items, order repos, then for each branch resolve state, stale base,
bring it up to date with main, test, read its review state, merge or mark it tested, tidy. run_tick is the entry point.

Approved branches go first: already tested green on the current main, then the other approved ones, then the untested ones."""
import logging
import concurrent.futures, contextlib, fcntl, json, os, pathlib, re, subprocess, threading, time, types

from swarm.core import history, settings, task as task_store
from swarm.core.landing import leaks, proof, ready as _rd, restack, reject as _rej
from swarm.core.landing.branch import (_active_holds, _hold_for, _hook_files, _live_hook_hold, _append_landed, _base_tid, _drop_job_reports, _drop_swarm_work, _dropped, _fork, _landed_skip, _main_ref, _ok_jobs, _park, _prep_repo,
                                       _proof, _ready_rows, _report_only_branch, _resolver_id, _review_none, _review_owner, _save, _set, _stale_base, _state, _tree_gate,
                                       _undo_blocklist, _upstream, _UP, _worktree, _write_landing, _g, git)
from swarm.core.landing.resolve import (_brief_done, _brief_text, _conflict_count, _conflict_count_cached, _conflict_hash, _conflict_text, _dropped_landed, _had_brief, _how, _main_intent,
                                        _enqueue, _queue_resolve, _queue_rv_resolve, _rebase_fresh_brief, _report_only_rv_conflict, _resolver_live, _review_branches,
                                        _review_refs, _rv_conflict_needs_resolve, _take_review_commits, _task_text)
from swarm.core.landing import state as landing_state
from swarm.core.landing.state import REPORT_FILE, is_blocked_undo, requested_files
from swarm.core.landing.testrun import (_batch_green, _box_gap, _dedupe_requirements, _dirty_tracked, _main_worktree, _candidate, _refresh_tested, _run_tests, _sandbox_drain, _tests_for,
                                        _limit, _tool_env_key, _train_has_lane_commits)
from swarm.core.paths import ROOT, fit_id, fit_parts_id, id_name
from swarm.core.config import _PASS_GIT_ID, _PASS_GIT_TTL

# Set by swarm.app; each default keeps this module importable and testable on its own.
_ROUTING_LOAD = lambda: {}                                  # routing.load
_ARCHIVE = lambda root, only: None                          # archive.hook
_TIDY_REAP = lambda repo, branches, root: None              # ops_loop.tidy_reap
_DB_PATH = lambda root: None                                # telemetry db_path
MIN_TEST_S = 60   # a branch's test wait is bounded by the pass budget left only when that is at least this many seconds

OPERATIONAL = ("res-", "resb-", "rb-", "rbb-", "req-", "prep-land", "surge-prep-land", "probe-", "split-")   # maintenance branches are inputs to their parent branch, not separately reviewable work
_FAN_GIT = {}   # the pass git-read cache id handed to the fan workers, whose threads start without it


def _fan_thread():
    pid, ttl = _FAN_GIT.get("pid"), _FAN_GIT.get("ttl")
    if pid is not None and ttl:
        _PASS_GIT_ID.set(pid); _PASS_GIT_TTL.set(ttl)
    view = _FAN_GIT.get("view")
    if view is not None:
        proof._PASS_REFS.set(view)
RED_TTL = 6 * 3600   # a cached test failure is run again after this
TIMEOUT_TTL = 1800
DELETED_TEST = re.compile(r"^-[ \t]*(?:async[ \t]+)?def[ \t]+(test_\w+)", re.M)
PAGE_FILE = re.compile(r"(?i)(?:^|/)(?:[^/]+\.(?:html?|xhtml|css|scss|sass|less|vue|svelte|astro|jsx|tsx|ejs|hbs|pug|twig|njk|liquid)|(?:pages|app|components?|views|layouts|templates?|routes|screens)/.*\.(?:[cm]?js|jsx|tsx?|vue|svelte|astro|html?))$")


_read_cache = landing_state.read_cache

def _deleted_tests(repo, base, sha):
    """Test function names the landing removes, so the merge message can name them (CODE_QUALITY_1224)."""
    out = git(repo, "diff", "--unified=0", f"{base}..{sha}", "--") or ""
    return sorted(set(DELETED_TEST.findall(out)))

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
        self.by_repo, self.runs, self.reported, self.tips = {}, {}, set(), {}
        self.auto = set(restack.auto_repos(cfg, self.root))
        self.st["auto_repos"] = sorted(self.auto)
        self.local = tuple(os.path.realpath(os.path.expanduser(str(x))) + os.sep for x in cfg.get("local_auto", []))
        self.pr_only = {os.path.realpath(os.path.expanduser(str(x))) for x in cfg.get("pr_only", [])}
        self.page_holds = _active_holds(cfg.get("page_hold", []) or [], now)
        self.tests = cfg.get("tests", {}) or {}
        self.per_tick = self.opt("landing.per_tick")
        self.tested_any = False
        self.marked = (time.monotonic(), sum(os.times()[:4]))
        self.phases = []
        self.lock, self.parallel, self.no_test = threading.RLock(), False, False
        self.test_slots = threading.BoundedSemaphore(max(1, int(self.opt("landing.parallel_tests") or 1)))

    def opt(self, key):
        """A landing.* setting from the config this pass was given."""
        return settings.get(key, {"landing": self.cfg})

    def is_auto(self, repo):   # local_auto: job repos under these dirs with no remote can never get an owner PR
        p = os.path.realpath(repo)
        return p in self.auto or (p.startswith(self.local) and not git(p, "remote"))

    def is_landing(self, repo):   # a repo the train lands (merges) or prepares an owner PR for; not a repo merely listed in train.json
        p = os.path.realpath(repo)
        return p in self.auto or p in self.pr_only or p.startswith(self.local)

    def _page_hold(self, repo, branch, main=None):
        """A branch of a repo listed in landing.page_hold that changes a visible page waits for its owner, like a branch hold."""
        if not getattr(self, "page_holds", None): return None
        h = _hold_for(self.page_holds, repo, branch)
        if not h: return None
        upstream = _upstream(repo)
        base = _fork(repo, branch, upstream) if upstream else (main or _main_ref(repo))
        pages = [f for f in git(repo, "diff", "--no-renames", "--name-only", f"{base}...{branch}").splitlines() if PAGE_FILE.search(f)]
        if not pages: return None
        return {"owner": h["owner"], "why": (h.get("why") or "visible page change") + ": page files " + ", ".join(pages[:5])}

    def _stackable(self, repo):   # PR-only repos stack their READY branches too: one suite run per stack instead of one per branch
        return self.is_auto(repo) or os.path.realpath(repo) in self.pr_only

    def _stable_tested(self, run, item):
        """Already tested green on this main: skip_unchanged will skip it, so no stack re-run either."""
        branch = item[0]
        v = self.st["branches"].get(branch, {}) or {}
        if v.get("state") != "tested": return False
        ref = _candidate(run.repo, v, branch)
        return v.get("src") == git(run.repo, "rev-parse", ref) and v.get("base") == git(run.repo, "rev-parse", run.base_ref)

    def say(self, name, branch, msg, **kw):
        """The one place a branch's outcome lands: set its state and record its result line."""
        if kw: _set(self.st, branch, **kw)
        if branch: self.reported.add(branch)
        self.results.append(f"{name} {branch}: {msg}" if name else f"{branch}: {msg}")
    # ---- gather
    def gather(self, only_repo, only_branch):
        ok_jobs, dropped, tstates = _ok_jobs(self.root), _dropped(self.root), _rd.train_states(self.root)
        # the tips as they were before any verdict was read: a merge is refused when one has moved since
        self.tips = {(os.path.realpath(r), br): sha for r in _rd.listed_repos(self.cfg, self.root) if os.path.isdir(r)
                     for br, sha in proof.lane_heads(r).items()}
        rows_now = _ready_rows(self.root, self.cfg)
        self.fresh_ready = {r[1] for r in rows_now if r[5] == "READY"}
        for r in rows_now:
            if only_branch and r[1] != only_branch: continue
            if only_repo and os.path.realpath(r[7]) != os.path.realpath(only_repo): continue
            if r[1] in dropped or tstates.get(r[1]) == "merged": continue
            verdicts = [x for x in (r[3] + "," + r[4]).split(",") if x != "none"]
            if r[5] == "READY" or tstates.get(r[1]) == "empty" or (not verdicts and r[8] in ok_jobs and not r[8].startswith(OPERATIONAL)):   # test finished unaudited branches before spending review tokens; drop-only branches are dead
                approved = not _review_owner(self.root, r[8]) and (r[5] == "READY" or _review_none(self.root, r[8]) or _report_only_branch(r[7], r[1], requested=requested_files(_brief_text(self.root, _base_tid(r[8], self.root))), brief=_brief_text(self.root, _base_tid(r[8], self.root))))
                self.by_repo.setdefault(r[7], []).append((r[1], r[8], r[0], approved))
        self._reenter_resolved(ok_jobs, dropped, only_repo, only_branch)
        self._close_dead_waiting(dropped, only_repo, only_branch)
        for repo, items in self.by_repo.items():
            for it in items: self.tips.setdefault((os.path.realpath(repo), it[0]), git(repo, "rev-parse", it[0]))   # a branch outside lane/
    def _listed(self, branch):
        return any(branch == it[0] for items in self.by_repo.values() for it in items)

    def _close_dead_waiting(self, dropped, only_repo=None, only_branch=None):
        """A waiting-resolver row that no gather lists and whose branch is gone, dropped or already on main gets a terminal state,
        so it stops holding a place in the queue of waits; a row that is still open stays as it is."""
        for branch, brst in list(self.st["branches"].items()):
            if brst.get("state") != "waiting-resolver" or self._listed(branch): continue
            if only_branch and branch != only_branch: continue
            repo = brst.get("repo", "")
            if only_repo and (not repo or os.path.realpath(repo) != os.path.realpath(only_repo)): continue
            if not (repo and os.path.isdir(repo)): state, note = "gone", "repo not found"
            elif not git(repo, "rev-parse", "--verify", "-q", branch): state, note = "gone", "branch deleted"
            elif branch in dropped: state, note = "parked", "branch dropped"
            elif landing_state.is_ancestor(repo, branch, _main_ref(repo)): state, note = "merged", "already on main"
            else: continue
            _set(self.st, branch, state=state, note=f"waiting for a resolver ended: {note}")
            self.results.append(f"{os.path.basename(repo)} {branch}: {state} (waiting resolver ended: {note})")

    def _reenter_resolved(self, ok_jobs, dropped, only_repo=None, only_branch=None):
        """A resolving row whose resolver brief is already done must re-enter the train (or get a terminal state with the reason),
        even when its branch is no longer listed in LAND_READY/work/."""
        root = self.root
        for branch, brst in list(self.st["branches"].items()):
            if brst.get("state") != "resolving" and not (brst.get("state") == "rv-conflict" and brst.get("res_id")): continue
            if only_branch and branch != only_branch: continue
            repo = brst.get("repo")
            if only_repo and repo and os.path.realpath(repo) != os.path.realpath(only_repo): continue
            rid = brst.get("res_id", "")
            if not rid or not _brief_done(root, rid): continue
            if not (repo and os.path.isdir(repo)):
                repo = next((r for r in restack.landing_repos(self.cfg, root)
                             if os.path.isdir(r) and git(r, "rev-parse", "--verify", "-q", branch)), "")
            if only_repo and (not repo or os.path.realpath(repo) != os.path.realpath(only_repo)): continue
            if not repo:
                self.say("", branch, f"gone (resolver {rid} done; branch or repo not found)", state="gone", note=f"resolver {rid} done; branch/repo not found")
                continue
            name = pathlib.Path(repo).name
            job_tid = brst.get("job_tid") or (restack.tid(branch) if branch.startswith("lane/") else _base_tid(restack.tid(branch), root))
            tid = _base_tid(job_tid, root)
            # the resolver's own output: the branch its job ran on (lane/res-<id>-swarm), or a -rs tip it left.
            # A resolver brief has review: none, so no verdict will ever make it READY: the parent's re-entry is its only consumer.
            raw = restack.tid(branch) if branch.startswith("lane/") else tid
            resolv = next((c for c in (f"lane/{rid}-swarm", f"lane/{raw}-rs", f"lane/{landing_state.norm_tid(raw)}-rs") if git(repo, "rev-parse", "--verify", "-q", c)), "")
            trainable = bool(resolv) and resolv not in dropped and not self._listed(resolv)
            def train_output():
                _set(self.st, resolv, parent=branch)
                self.by_repo.setdefault(repo, []).append((resolv, rid, name, _review_none(root, job_tid) and not _review_owner(root, rid)))
            if not git(repo, "rev-parse", "--verify", "-q", branch):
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
            verdicts, changed = _rd.standing(repo, _main_ref(repo), branch, _base_tid(tid, root), root)
            veto = "land" in verdicts and _rd.policy_block(repo, _main_ref(repo), branch, _base_tid(tid, root), verdicts, root)
            land = "land" in verdicts and not veto
            if not (land or (not verdicts and not changed and (job_tid in ok_jobs or tid in ok_jobs))):
                if trainable and not verdicts and not changed:   # no verdict exists and none is coming: land the resolver's output itself
                    self.say(name, branch, f"parked (resolver {rid} output {resolv} is trained)", state="parked", note=f"resolver {rid} done; parent not READY, its output {resolv} is trained")
                    train_output()
                else:
                    self.say(name, branch, f"parked (resolver {rid} done; branch is not READY)", state="parked",
                             note=f"resolver {rid} done; branch {veto or (_rd.CHANGED if changed and not verdicts else 'is not READY (no land verdict)')}")
                continue
            approved = not _review_owner(root, job_tid) and (land or _review_none(root, job_tid) or _report_only_branch(repo, branch, requested=requested_files(_brief_text(root, _base_tid(job_tid, root))), brief=_brief_text(root, _base_tid(job_tid, root))))
            self.by_repo.setdefault(repo, []).append((branch, job_tid, name, approved))
    # ---- order
    def order(self):
        st = self.st
        served = st.setdefault("repo_served", {})
        rpass = st.setdefault("repo_pass", {})
        pass_no = st["pass_seq"] = st.get("pass_seq", 0) + 1
        holds = _active_holds(self.cfg.get("hold", []), self.now)   # a hold names its owner, why and until; an expired one lapses
        repos = []
        for repo, items in sorted(_rd.owned(self.by_repo).items(), key=lambda kv: _repo_key(kv[0], kv[1], pass_no, rpass, served, self.auto)):
            h = holds.get(os.path.realpath(repo))
            if h:
                self.results.append(f"{items[0][2]} held by {h['owner']}: {h['why']}; {len(items)} candidate(s) wait: {', '.join(it[0] for it in items)}")   # name the hold, never drop it silently
                self.reported.update(it[0] for it in items)
                continue
            keep, hooks = [], _hook_files(repo)
            for it in items:
                bh = _hold_for(holds, repo, it[0]) or _live_hook_hold(self.root, repo, it[0], files=hooks, landing=self.cfg) or self._page_hold(repo, it[0])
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
        blocked = _undo_blocklist(self.root, repo, self.opt("landing.undo_file"))   # a branch on the undo list never merges
        if blocked:
            for it in items:
                if is_blocked_undo(it[0], blocked):
                    self.say(name, it[0], "refused (on the undo list)", state="refused-undo", note="on the undo list")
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
        # a never-tried conflicting branch goes before clean ones (it needs no test slot), then fewest-behind-main first and older first, so a slot is not spent on the oldest far-behind branch,
        # and a branch already resolving (a resolver re-queue) never displaces never-tried READY work: it sorts last
        base_sha = git(repo, "rev-parse", base_ref)
        def item_key(it):
            br, v = it[0], st["branches"].get(it[0], {}) or {}
            if v.get("state") == "main-moved": return (-1, 0, br)   # main moved at its last merge: closest to landing, before new work
            tried = v.get("tried", 0) or 0
            requeue = v.get("state") in ("resolving", "rv-conflict") and v.get("res_id")
            if v.get("state") == "waiting-resolver": return (-1, 1, v.get("since") or 0, br)   # a waiting conflict takes the free slot oldest first, ahead of new work
            if it[3] and v.get("state") == "tested" and v.get("base") == base_sha:
                return (-1, 2, tried, br)   # already tested green on this main: closest to landing, before never-tried work
            if requeue or tried:
                return (3 if requeue else 1, tried, _conflict_count_cached(repo, base_ref, br, _fork(repo, br, base_ref) if is_pr else None), br)
            age = git(repo, "log", "-1", "--format=%ct", br) or "0"
            try: age = int(age)
            except ValueError: age = 0
            behind = git(repo, "rev-list", "--count", f"{br}..{base_ref}") or "0"
            try: behind = int(behind)
            except ValueError: behind = 0
            conflicts = _conflict_count_cached(repo, base_ref, br, _fork(repo, br, base_ref) if is_pr else None)
            return (0, 0 if conflicts else 1, behind, age, br)
        items = sorted(items, key=item_key)
        self.runs[repo] = run = types.SimpleNamespace(
            repo=repo, name=name, is_pr=is_pr, main=base_ref, base_ref=base_ref, wt=self.root / "work" / f"train-{name}", count=0, passed=[], green={}, pending=[], conflicts=set(),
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
        if not (approved and v.get("tested") and self._stackable(repo)): return False
        ref = _candidate(repo, v, branch)
        reviews = [] if branch.startswith(("lane/rv-", "lane/rv2-")) else _review_branches(repo, self.root, job_tid)
        rvkey = ",".join(sha for _, sha in reviews)
        return (v["tested"] == git(repo, "rev-parse", ref) and v.get("base") == git(repo, "rev-parse", _main_ref(repo))
                and v.get("rv", "") == rvkey)
    def mark(self, phase):
        """Where a pass's time goes, in the journal and OPS_LOOP.log: wall and CPU seconds (children included) since the last mark."""
        now = (time.monotonic(), sum(os.times()[:4]))
        wall, cpu = now[0] - self.marked[0], now[1] - self.marked[1]
        self.phases.append((phase, wall, cpu))
        print(f"phase: {phase} {wall:.0f}s cpu {cpu:.0f}s", flush=True)
        self.marked = now
    def log_phases(self):
        """One OPS_LOOP.log line per pass with its per-phase wall seconds, so pass time can be split without the journal."""
        if not self.phases: return
        line = (time.strftime("%m-%d %H:%MZ", time.gmtime()) + "\ttrain\tphases " +
                " ".join(f"{p}={w:.1f}s" for p, w, _ in self.phases) +
                f" total={sum(w for _, w, _ in self.phases):.1f}s")
        try:
            with open(pathlib.Path(self.root) / "OPS_LOOP.log", "a") as f: f.write(line + "\n")
        except OSError:
            pass

    def run(self):
        repos = self.order()
        self.mark("order")
        self.pr_flow(reconcile_only=True)   # clear or record finished batch PRs before the test phases
        deadline = self.deadline = time.monotonic() + float(self.cfg.get("pass_budget_s", 600))
        for repo in repos:   # proven work first, in every repo the pass has time for
            if self.runs and time.monotonic() >= deadline: break
            for item in [x for x in self.by_repo[repo] if self._proven(repo, x)]:
                run = self._repo(repo)
                if run and item in run.approved and run.count < self.per_tick and self._proven(repo, item):
                    run.approved.remove(item)
                    self.branch(run, item)
        def approved(repo):   # then the other approved work, repos side by side: one slow suite holds up no other repo
            held = any(x[3] and self._main_moved(x) for x in self.by_repo[repo])   # a main-moved branch waits for no budget: it is closest to landing
            if not held and time.monotonic() >= deadline and all(self._proven(repo, x) for x in self.by_repo[repo] if x[3]): return   # a slow repo never delays another repo's stack test
            run = self._repo(repo) if any(x[3] for x in self.by_repo[repo]) else None
            if not run or not run.approved: return
            while True:
                conflicts = run.conflicts
                stack_ready = [it for it in run.approved if not self._stable_tested(run, it)]   # a tested branch on this main is skipped by skip_unchanged: no stack re-run either
                if self._stackable(repo) and stack_ready and run.count < self.per_tick and any(it[0] not in conflicts for it in stack_ready):
                    run.passed, run.green = _batch_green(self.root, repo, run.wt, run.base_ref, self.st, stack_ready, self.per_tick - run.count, self.tests, run.name, deadline, conflicts, self._unlocked, self.opt("landing.requirements_file"), run_tests=self._run_test, workers=self.worker_count())
                else:
                    run.passed, run.green = [], {t: True for t, tested in run.green.items() if tested}
                # Stack probing skips known conflicts. Keep them ahead of newly discovered ones.
                conflicts.update(x[0] for x in run.approved if self.st["branches"].get(x[0], {}).get("state") == "waiting-resolver")
                # stack order, so each merge gives a tree already tested; the stack's conflicts next: they need no test slot, so a full stack cannot starve a resolver
                run.approved.sort(key=lambda x: run.passed.index(x[0]) if x[0] in run.passed else len(run.passed) + (x[0] not in conflicts))
                fits = lambda: run.approved and (run.count < self.per_tick or run.approved[0][0] in conflicts)
                before = (run.count, run.base_ref, len(run.approved))
                main_sha = git(repo, "rev-parse", run.main)
                while run.pending or fits():
                    nxt = run.approved[0] if fits() else None
                    if run.count and time.monotonic() >= deadline and nxt and not self._main_moved(nxt) and nxt[0] not in run.passed and nxt[0] not in conflicts: nxt = None
                    if run.pending and (not nxt or nxt[0] not in run.passed): self.settle(run)   # may put branches back at the front
                    elif not nxt: break
                    else: self.branch(run, run.approved.pop(0))
                # a partial stack landed or main moved: rebuild a stack on the new base instead of testing the rest one by one
                if not run.approved or not self._stackable(repo): break
                if run.count >= self.per_tick or time.monotonic() >= deadline: break
                progressed = (run.count, run.base_ref, len(run.approved)) != before
                landed = run.base_ref == run.main and git(repo, "rev-parse", run.main) != main_sha   # main moved forward
                if not (progressed and landed) or not any(it[0] not in run.conflicts and not self._stable_tested(run, it) for it in run.approved): break
        self.mark("proven")
        self._fan(repos, approved)
        self.mark("approved")
        self._untested(repos, deadline)
        self.mark("untested")
        self._drain(repos)
        self.mark("drain")
        self.pr_flow()
        self.account()
    def _untested(self, repos, deadline):
        """Then the untested. Past the budget one forced test per pass, and a repo it skips keeps its wait, so it is served first next pass.
        One thread per repo, landing.parallel_tests at once: the pass lock covers everything but the test run itself."""
        def serve(repo):
            if any(x[3] and self._main_moved(x) for x in self.by_repo[repo]): return   # a main-moved branch goes before new work, next pass
            if self.tested_any and time.monotonic() >= deadline: return
            run = self._repo(repo) if any(not x[3] for x in self.by_repo[repo]) else None
            if not run: return
            limit = max(self.per_tick, run.count + 1)
            fresh = [it for it in run.untested if not self._stable_tested(run, it)]   # a tested branch on this main needs no stack re-run
            if self._stackable(repo) and len(fresh) >= 2:   # the unreviewed of one repo share one stack test; each green member is recorded tested
                sources = {}
                if self.per_tick - run.count >= 2: self.tested_any = True   # the stack test is this pass's one, so no other repo runs past the budget
                run.passed, run.green = _batch_green(self.root, repo, run.wt, run.base_ref, self.st, fresh, self.per_tick - run.count,
                                                     self.tests, run.name, deadline, run.conflicts, self._unlocked, self.opt("landing.requirements_file"), sources,
                                                     run_tests=self._run_test, workers=self.worker_count())
                if run.passed: self.tested_any = True
                tested = next((t for t, ok in run.green.items() if ok), "")
                run.count += len(run.passed)   # one slot per served branch, as when a stack is merged
                for item in [x for x in run.untested if x[0] in run.passed]:
                    branch, job_tid = item[0], item[1]
                    ref, src, base = sources[branch]
                    self.st["tries"] = self.st.get("tries", 0) + 1
                    _set(self.st, branch, state="tested", tested=src, repo=str(repo), tid=_base_tid(job_tid, self.root), candidate=ref,
                         train=run.base_ref, sha="", src=src, main=base, base=base, rv="", job_tid=job_tid, tried=self.st["tries"],
                         note="test pass (stack" + (f" tree {tested[:12]}" if tested else "") + ")")
                    run.untested.remove(item)
                    self.say(run.name, branch, f"tested (stack), awaiting review ({run.base_ref})")
            while run.untested and run.count < limit:
                if self.tested_any and time.monotonic() >= deadline: break
                self.branch(run, run.untested.pop(0))
        self._fan(repos, serve)

    def _fan(self, repos, serve):
        """serve(repo) for each repo in order, landing.parallel_tests at once. The pass lock covers everything but the test runs."""
        from swarm.core.config import _PASS_GIT_ID as pid_cv
        main_pid = pid_cv.get()
        def one(group):
            from swarm.core.config import _PASS_GIT_ID as pid_cv, _PASS_GIT_TTL as ttl_cv
            tok_t = ttl_cv.set(86400.0)
            tok_p = None
            if pid_cv.get() is None and main_pid: tok_p = pid_cv.set(main_pid)
            try:
                for repo in group:
                    with self.lock: serve(repo)
            finally:
                ttl_cv.reset(tok_t)
                if tok_p is not None: pid_cv.reset(tok_p)
        workers = self.opt("landing.parallel_tests")
        if workers <= 1: return one(repos)
        _FAN_GIT["pid"], _FAN_GIT["ttl"] = _PASS_GIT_ID.get(), _PASS_GIT_TTL.get()
        _FAN_GIT["view"] = proof.pass_view()
        named = {}   # repos of one folder name share the train worktree, so one thread takes them in turn
        for repo in repos: named.setdefault(self.by_repo[repo][0][2], []).append(repo)
        self.parallel = True
        try:
            with concurrent.futures.ThreadPoolExecutor(workers, initializer=_fan_thread) as pool:
                for done in [pool.submit(one, group) for group in named.values()]: done.result()
        finally: self.parallel = False

    def _drain(self, repos):
        """Every branch the test slots did not reach still gets each outcome that needs no test: landed, report-only, conflict, stale base,
        a finished resolver, a tree already proven. One that needs a test waits."""
        self.no_test = True
        turns = [self.st.setdefault(k, {}) for k in ("repo_pass", "repo_served")]
        for repo in repos:
            before = [(d, d.get(repo)) for d in turns] if repo not in self.runs else []
            run = self._repo(repo)
            for d, was in before:   # a drain is no turn: the repo keeps its place for the next test slot
                if was is None: d.pop(repo, None)
                else: d[repo] = was
            if not run: continue
            run.passed, run.green = [], {t: True for t, tested in run.green.items() if tested}
            for queue in (run.approved, run.untested):
                waiting, queue[:] = queue[:], []
                for item in waiting:
                    if not self._proven(repo, item): self.branch(run, item)   # proven merges keep to the pass budget, and go first next pass
                    if item[0] not in self.reported: queue.append(item)
    @contextlib.contextmanager
    def _unlocked(self):
        """The pass lock dropped, so other repos move while this one tests."""
        if not self.parallel:
            yield
            return
        self.lock.release()
        try: yield
        finally: self.lock.acquire()

    def worker_count(self):
        return max(1, int(self.opt("landing.parallel_tests") or 1))
    def _run_test(self, cmd, wt):
        cap = self._budget_cap()   # stack tests are bounded by the pass budget left too
        with self.test_slots: return _run_tests(cmd, wt, cap)   # shared across repos and side-by-side branches of one repo
    def _test(self, cmd, wt, cap=None):
        with self._unlocked():
            with self.test_slots: return _run_tests(cmd, wt, cap)
    def _budget_cap(self):
        """Test wait bound from what is left of the pass budget, when that is under landing.test_timeout_s; None keeps the setting."""
        if getattr(self, "deadline", None) is None: return None
        left, limit = int(self.deadline - time.monotonic()), _limit()
        return left if left < limit and left >= MIN_TEST_S else None
    def _test_cap(self, b):
        """This branch's test wait bound: what is left of the pass budget, when that is under landing.test_timeout_s. None keeps the setting
        (no budget, budget not binding, or under MIN_TEST_S, which the pass output says)."""
        if getattr(self, "deadline", None) is None: return None
        left, limit = int(self.deadline - time.monotonic()), _limit()
        if left >= limit: return None
        if left < MIN_TEST_S:
            self.say(b.name, b.branch, f"test wait not bounded by the pass budget: {max(left, 0)} s left, under {MIN_TEST_S} s; the test setting {limit} s applies")
            return None
        return left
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
        b = types.SimpleNamespace(run=run, repo=repo, name=name, branch=branch, job_tid=job_tid, tid=_base_tid(job_tid, self.root), approved=approved,
                                  item=item, is_pr=run.is_pr, wt=run.wt)
        b.ids = dict(repo=str(repo), tid=b.tid, job_tid=job_tid)
        b.before = dict(self.st["branches"].get(branch, {}))   # a branch that only waits for a test goes back to this
        b.brst = self.st["branches"].setdefault(branch, {})
        b.retried = False
        while True:
            b.main = run.base_ref   # the merges still waiting for the stack's tested tree, else main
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
        b.source = _candidate(repo, brst, branch)
        b.candidate = branch
        b.rv_resolve = brst.get("state") == "rv-conflict" and bool(brst.get("res_id"))
        resolving = brst.get("state") == "resolving" or b.rv_resolve
        b.from_resolver = False
        if resolving:
            rid = brst.get("res_id", "")
            cur = ",".join(sha for _, sha in _review_branches(repo, self.root, b.job_tid)) if b.rv_resolve else None
            if b.rv_resolve and not cur:   # every review branch it was bought for is gone (dropped): nothing left to resolve
                _set(st, branch, state="", res_id=None, attempts=0)
                b.brst = st["branches"].setdefault(branch, {})
                b.rv_resolve = resolving = False
            elif not rid or not _brief_done(self.root, rid):
                self.say(b.name, branch, f"resolving ({rid})")
                return True
        made_for = brst.get("res_tip") or (brst.get("src") if b.rv_resolve else (brst.get("res_pair") or [None])[0])   # rows asked before res_tip was kept
        if resolving and made_for != git(repo, "rev-parse", branch):   # the parent moved: that resolve is of older content
            _set(st, branch, state="", res_id=None, attempts=0)
            b.brst = st["branches"].setdefault(branch, {})
            b.rv_resolve = resolving = False
        if resolving:
            raw = restack.tid(b.branch) if b.branch.startswith("lane/") else b.tid
            for rb in [f"lane/{rid}-swarm"] + ([f"lane/{raw}-rs", f"lane/{landing_state.norm_tid(raw)}-rs"] if rid.startswith("rb-") else []):
                if git(repo, "rev-parse", "--verify", "-q", rb):
                    b.candidate, b.from_resolver = rb, True
                    break
        else:
            b.candidate = b.source

    def skip_unchanged(self, b):
        """Nothing to do when the branch, main and reviews are as last time, or a park or stale-base answer still holds."""
        st, repo, branch, brst, main = self.st, b.repo, b.branch, b.brst, b.main
        b.reviews = _review_branches(repo, self.root, b.job_tid) if not (b.rv_resolve and b.from_resolver) and not branch.startswith(("lane/rv-", "lane/rv2-")) else []
        b.rvkey = brst.get("rv", "") if b.rv_resolve and b.from_resolver else ",".join(sha for _, sha in b.reviews)
        b.sha_main = git(repo, "rev-parse", main)
        b.cand_sha = git(repo, "rev-parse", b.candidate)
        b.loc = git(repo, "rev-parse", _main_ref(repo)) if b.is_pr else b.sha_main   # the runner's train_tested compares "main" to the local tip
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
        if _box_gap(brst.get("note", "")):
            stable = False   # a failure the box could not run (missing tool, module or ref) is no test result
        if brst.get("state") in ("test-failed", "test-timeout") and brst.get("envkey", "") != _tool_env_key():
            stable = False   # cached before the check saw its tool dirs: run it once more under this PATH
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
        bid = fit_parts_id("rb-", id_name(b.name), restack.tid(candidate))
        if (root / "queue-merged" / f"{bid}.md").exists():
            bid = fit_id("", bid, f"-{(b.cand_sha or b.sha_main)[:6]}")
        if _dropped_landed(root, bid):
            self.stats["cached"] += 1   # dropped as landed: never re-create the same resolver id
            self.say(b.name, branch, f"refused stale-base ({s}) resolver {bid} dropped as landed")
            return True
        spent = _rd.rebase_spent(root, candidate)   # one rebase per branch (queued, running or already ran)
        if not git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{candidate}"):
            self.stats["folded"] += 1
            self.say(b.name, branch, f"refused stale-base ({s}) branch renamed or gone, no rebase", stale_bid=bid)
            return True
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
        if b.branch in b.run.conflicts and b.run.count > self.per_tick:   # let past the slot limit as a stack conflict, but it applies: it waits for a slot
            b.run.count -= 1
            self.say(b.name, b.branch, "waiting (no test slot left this pass)")
            return True

    def conflict(self, b, joins):
        """A real conflict: one resolve per conflict, else park."""
        if b.branch in b.run.conflicts: b.run.count -= 1   # skipped in the stack scan, no test slot used
        st, root, repo, wt, main, branch, candidate, brst, rr = self.st, self.root, b.repo, b.wt, b.main, b.branch, b.candidate, b.brst, b.rr
        files = git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
        hunks = _conflict_text(wt, files)
        _g(wt, "merge" if joins else "rebase", "--abort")
        attempts = int(brst.get("attempts", 0)) + 1
        note = f"conflict{'' if not rr else f' ({rr} rerere-resolved)'}: " + ",".join(files)
        chash = _conflict_hash(repo, b.sha_main, candidate, b.mbase)
        tag = f" ({rr} rerere-resolved)" if rr else ""
        asked = dict(state="resolving", attempts=attempts, note=note, conflict=True, conflict_pair=b.pair, res_pair=b.pair, res_hash=chash, res_tip=git(repo, "rev-parse", branch), **b.ids)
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
        refs, asked, brief = ([] if branch.startswith(("lane/rv-", "lane/rv2-")) else _review_refs(repo, self.root, b.job_tid)), requested_files(_brief_text(self.root, b.tid)), _brief_text(self.root, b.tid)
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
        if leaks.scanned(repo, self.opt("landing.scan_repos")) and (hits := leaks.found(repo, b.sha_main, train, private_files=self.opt("landing.scan_private_files"))):
            what = "; ".join(hits[:5]) + (f"; {len(hits) - 5} more" if len(hits) > 5 else "")
            self.say(b.name, branch, f"refused private value in added lines: {what}", state="leak",
                     train=train, src=b.src, main=b.loc, base=b.sha_main, rv=b.rvkey, note="refused: private value in added lines: " + what, **b.ids)
            b.run.count -= 1   # nothing was tested: the slot goes to the next branch
            return True
        req_file = self.opt("landing.requirements_file")
        if req_file and _dedupe_requirements(wt, repo, req_file, b.src):
            rc, o = _g(wt, "commit", "-qam", f"Keep one row per requirement in {req_file}")
            if rc:
                self.say(b.name, branch, f"refused {req_file} dedupe: {o[-80:]}", state="", note=f"requirements dedupe failed: {o[-120:]}")
                b.run.count -= 1
                return True
        if req_file and history.requirements_stale(repo, b.sha_main, train, name=req_file):
            b.req_note = f"{req_file} row is missing: the lander can add it for this change"
            self.say(b.name, branch, "note: " + b.req_note)
        branch_base = git(repo, "merge-base", main, branch)
        ahead = int(git(repo, "rev-list", "--count", f"{branch_base}..{branch}") or 0) if branch_base else 0
        # commits that add up to no change (their content is already on main): merging them only moves main, and every other branch is retested
        if ahead == 0 or _g(wt, "diff", "--quiet", b.sha_main, train)[0] == 0:
            self.say(b.name, branch, "no change against main (not landed)", state="empty", train=train, sha=git(repo, "rev-parse", train), src=b.src,
                     main=b.loc, base=b.sha_main, rv=b.rvkey, note="no change against main")
            b.run.count -= 1   # nothing was tested: the slot goes to the next branch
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
            self.say(b.name, branch, f"blocked {why} -> resolving {rid}", state="rv-conflict", res_id=rid, attempts=attempts, res_tip=git(repo, "rev-parse", branch), **held)
        return True

    def test(self, b):
        """Test the train tree; a tree already tested green (the batch stack, or this branch on this main) is not tested again."""
        repo, wt, branch, train, brst = b.repo, b.wt, b.branch, b.train, b.brst
        b.tcmd = tcmd = _tests_for(repo, wt, b.sha_main, train, self.tests, b.name)   # a sha: a test box has no origin/<default>
        b.sha = git(repo, "rev-parse", train)
        tree = git(repo, "rev-parse", f"{b.sha}^{{tree}}")
        proven = (brst.get("tested") == b.src and brst.get("base") == b.sha_main
                  and git(repo, "rev-parse", f"{brst.get('sha')}^{{tree}}") == tree)
        b.certain = proven or b.run.green.get(tree, True) or not self.is_auto(b.repo)   # False: only a later tree of the stack was tested, so main may not stop here; a repo the train never merges has no main to stop
        if tree in b.run.green or proven or (not self.is_auto(b.repo) and b.branch in b.run.passed): ok, tail = True, ""
        elif b.run.pending:   # the stack broke before this branch
            self.settle(b.run)
            return "rebuild"
        else:
            if self.no_test:   # not a try: a half-updated row (a new src beside an old "tested") must not read as answered next pass
                self.st["branches"][branch] = b.before
                why = "pass budget reached" if time.monotonic() >= self.deadline else "per-tick limit"
                self.say(b.name, branch, f"waiting ({why}; needs a test)")
                return True
            if not b.approved: self.tested_any = True   # set by a test that runs, not by a branch that needed none
            b.run.passed = []   # off the stack: the rest need their own tests, inside the pass budget
            cap = self._test_cap(b)
            ok, tail = self._test(tcmd, wt, cap)
            if ok is None and cap:   # the pass budget ended this wait: no verdict on the branch, the next pass tests it
                self.st["branches"][branch] = b.before
                self.say(b.name, branch, f"waiting (pass budget: test cut at {cap} s; {tail})")
                return True
            if ok and (git(repo, "rev-parse", train), git(wt, "rev-parse", "HEAD")) != (b.sha, b.sha): ok, tail = False, "the test command moved the train branch: what passed is not what was built (host)"
        b.tag = (f" ({b.rr} rerere-resolved)" if b.rr else "") + (f" ({b.req_note})" if getattr(b, "req_note", "") else "")
        where = dict(rv=b.rvkey, train=train, sha=b.sha, src=b.src, main=b.loc, base=b.sha_main)
        if ok is None:
            self.say(b.name, branch, f"not tested {tail}", state="test-timeout", tested="", failed_at=self.now, envkey=_tool_env_key(), note=f"NOT TESTED `{tcmd}`: {tail}{b.tag}", **where)
            return True
        if not ok:
            note = f"FAIL `{tcmd}`: {tail}{b.tag}"
            self.say(b.name, branch, f"blocked test {note}", state="test-failed", tested="", failed_at=self.now, envkey=_tool_env_key(), note=note, **where)
            return True
        cand_tid = b.candidate.removeprefix("lane/").removesuffix("-swarm") if b.candidate.startswith("lane/") else b.tid
        b.record = dict(state="tested", tested=b.src, repo=str(repo), tid=b.tid, candidate=b.candidate, review_tid=cand_tid, note="test pass" + b.tag, **where)
        if b.certain: _set(self.st, branch, **b.record)

    def land(self, b):
        """Merge an approved branch of an auto repo into main as a merge commit; anything else stays tested."""
        main, branch, train = b.main, b.branch, b.train
        if _review_owner(self.root, b.job_tid) or _review_owner(self.root, b.tid):
            return self.say(b.name, branch, f"tested, waits for its owner ({train})", note="waits for its owner")
        if not b.approved:
            return self.say(b.name, branch, f"tested, awaiting review ({train})")
        if not self.is_auto(b.repo):
            rp = os.path.realpath(b.repo)
            if rp in self.pr_only and _upstream(b.repo) and not self._pr_barred(b.repo):
                return self.say(b.name, branch, f"batch PR ({train})", note="batch PR landing")
            return self.say(b.name, branch, f"tested, ready for owner PR ({train}{f' off {main}' if b.is_pr else ''}){b.tag}")
        return self.merge(b)

    def _stopped(self, b):
        """Why this branch may not merge after all: drops and holds read at the start of the pass are minutes old by now. (message, state) or None."""
        repo, branch = b.repo, b.branch
        if gone := _dropped(self.root) & {branch, b.candidate}:
            return f"dropped during the pass ({', '.join(sorted(gone))}), not merged", dict(state="dropped", note="closed by swarm drop during the pass")
        for ref in {branch, b.source, b.candidate}:
            if (was := self.tips.get((os.path.realpath(repo), ref))) and git(repo, "rev-parse", ref) != was:
                return f"{ref} moved during the pass, not merged", {}
        if _rd.newest_verdict(b.tid, self.root) == "drop": return "review verdict drop during the pass, not merged", {}
        bad, why = _rej.rejected(self.root, repo, branch, ask=True)   # ask GitHub now, for the merge itself, not for every waiting branch
        if bad: return f"refused (rejected: {why})", dict(state="refused-reject", note="rejected work")
        holds = _active_holds((_ROUTING_LOAD().get("landing") or {}).get("hold", []), time.time())
        h = (_hold_for(holds, repo, branch) or (b.candidate != branch and _hold_for(holds, repo, b.candidate))
             or _live_hook_hold(self.root, repo, branch, b.main, b.train, landing=self.cfg) or self._page_hold(repo, branch, b.main))
        if h: return f"held branch {h.get('branch') or branch} by {h['owner']} during the pass: {h['why']}, not merged", {}

    def merge(self, b):
        """Make the merge commit of the tested commit, then move main to it. In a stack whose later tree is the tested one, main waits for that tree."""
        repo, run, branch, sha = b.repo, b.run, b.branch, b.sha
        mwt = _main_worktree(repo, run.main)
        at = dict(train=b.train, sha=sha)
        overlap = sorted(set(git(repo, "diff", "--name-only", b.sha_main, sha).splitlines()) & _dirty_tracked(mwt)) if mwt else []
        if overlap:
            return self.say(b.name, branch, f"refused merge (dirty tracked overlap: {', '.join(overlap)})", state="dirty-overlap", note="tracked dirty: " + ",".join(overlap), **at)
        if git(repo, "rev-parse", run.main) != (run.pending[0].sha_main if run.pending else b.sha_main):
            self.unstack(run)
            if b.retried or time.monotonic() >= self.deadline:
                return self.say(b.name, branch, "refused merge (main moved during run)", state="main-moved", note="main moved during run", **at)
            return "rebuild"   # rebuild the tree on the new main and test it again, in this same pass
        if stop := self._stopped(b): return self.say(b.name, branch, stop[0], **stop[1])
        trailer = self.opt("landing.trailer")
        msg = f"Merge {branch}\n\nTested: {' '.join(b.tcmd.split())} pass"
        if cut := _deleted_tests(repo, b.sha_main, sha): msg += "\nDeleted tests: " + ", ".join(cut)
        msg += f"\n{trailer}" if trailer else ""
        rc, b.merged = _g(repo, "commit-tree", f"{sha}^{{tree}}", "-p", b.sha_main, "-p", sha, "-m", msg)   # by sha: the tested tree, whatever the train branch says now
        why = b.merged if rc else ""
        if not why and not b.certain:
            run.pending.append(b); run.base_ref = b.merged
            return
        if why := why or self._move_main(run, b.merged):
            self.unstack(run)
            return self.say(b.name, branch, f"merge failed {why[-80:]}", state="merge-failed", note=why[-120:], **at)
        self._landed(run, b)

    def _move_main(self, run, new):
        """Fast-forward main, and the checkout that has it, to new; "" or why not."""
        mwt = _main_worktree(run.repo, run.main)
        if not mwt:
            why = _worktree(run.repo, run.wt, run.main)
            rc, o = (1, why) if why else _g(run.wt, "checkout", "-q", run.main)
            if rc: return f"checkout {run.main}: {o[-80:]}"
        rc, o = _g(mwt or run.wt, "merge", "--ff-only", "-q", new)
        if not mwt: _g(run.wt, "checkout", "-q", "--detach")   # the train worktree never keeps main
        return "" if not rc and git(run.repo, "rev-parse", run.main) == new else o or f"{run.main} is not at the merge"

    def _landed(self, run, *last):
        done, run.pending, run.base_ref = [*run.pending, *last], [], run.main
        for b in done: self.tidy(b)

    def settle(self, run):
        """The stack ended before its tested tree: main moves to the merges made so far only when their own tree passes."""
        if not run.pending: return
        cmd = " && ".join(dict.fromkeys(p.tcmd for p in run.pending))
        ok = False
        if not _worktree(run.repo, run.wt, run.base_ref):
            # the merges main never got are the stack's already-tested prefix: their trees were probed green, so their own tree passes without another full run
            trees = [git(run.repo, "rev-parse", f"{p.merged}^{{tree}}") for p in run.pending]
            if trees and all(run.green.get(t) is True for t in trees):
                ok = True
                _g(run.wt, "checkout", "-q", "--detach", run.base_ref)
            else:
                try:
                    ok = self._test(cmd, run.wt, self._budget_cap())[0] is True
                finally:
                    _g(run.wt, "checkout", "-q", "--detach", run.base_ref)   # free main so the main worktree can fast-forward
        if ok and not any(self._stopped(p) for p in run.pending) and git(run.repo, "rev-parse", run.main) == run.pending[0].sha_main and not self._move_main(run, run.base_ref):
            self._landed(run)
        else: self.unstack(run)

    def unstack(self, run):
        """Forget the merges main never got; their branches are served again, each with its own test."""
        run.approved[:0] = [p.item for p in run.pending]
        run.count -= len(run.pending)
        run.pending, run.base_ref, run.passed, run.green = [], run.main, [], {t: True for t, tested in run.green.items() if tested}

    def tidy(self, b):
        """Record a merge main holds (saved first: the proof reads this row, and a pass cut short must not forget a merge), then reap."""
        st, root, repo, main, branch, sha = self.st, self.root, b.repo, b.run.main, b.branch, b.sha
        msha = git(repo, "rev-parse", "--short", b.merged)
        _set(st, branch, **b.record)
        _set(st, branch, state="merged", train=b.train, sha=msha, note="merged" + b.tag)
        _save(root, st)
        try:   # also record the landing atomically in the unified task table; never blocks a merge
            task_store.land_task(_DB_PATH(root), b.job_tid, source_sha=sha, landed_sha=b.merged, branch=branch)
        except Exception as exc: logging.getLogger(__name__).debug("task land record failed: %s", type(exc).__name__)
        if not _append_landed(root, branch, repo, sha, main): _set(st, branch, note="merged; no-change, not landed" + b.tag)
        if b.brst.get("parent"):
            _set(st, b.brst["parent"], state="merged", note=f"resolver output {branch} landed")
        if branch not in st["merged_today"]["branches"]:
            st["merged_today"]["branches"].append(branch)
        try:   # the moment a branch is merged: drop its (and its resolver's) clean idle worktree, branch kept
            _TIDY_REAP(repo, [branch] + ([b.candidate] if b.candidate and b.candidate != branch else []), root=root)
        except Exception as exc: logging.getLogger(__name__).debug("tidy reap failed: %s", type(exc).__name__)
        self.say(b.name, branch, f"merged {msha} ({b.train}){b.tag}")

    # ---- batch PR for pr_only repos: the train opens the batch PR itself
    def _gh(self, repo, *args):
        try:
            done = subprocess.run(["gh", *args], cwd=str(repo), capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            return 124, "gh unavailable"
        return done.returncode, (done.stdout + done.stderr).strip()

    def _pr_barred(self, repo):
        url = git(repo, "remote", "get-url", "origin") or git(repo, "remote", "-v") or ""
        barred = settings.get("landing.no_merge", {"landing": self.cfg}) or []
        return any(str(x).lower() in url.lower() for x in barred)

    def _pr_eligible(self, repo, item, upstream):
        """A tested READY approved branch this repo's batch PR may carry."""
        branch, job_tid = item[0], item[1]
        if _dropped(self.root) & {branch}: return False
        v = self.st["branches"].get(branch) or {}
        if v.get("state") != "tested" or not item[3]: return False
        if _review_owner(self.root, job_tid) or _review_owner(self.root, _base_tid(job_tid, self.root)): return False
        if self._page_hold(repo, branch, upstream): return False
        if v.get("base") != git(repo, "rev-parse", upstream): return False
        if _g(repo, "merge-base", "--is-ancestor", branch, upstream)[0] == 0: return False
        if _landed_skip(self.root, repo, upstream, branch, job_tid): return False
        tid = _base_tid(job_tid, self.root)
        if not git(repo, "rev-parse", "--verify", "-q", f"lane/{tid}-train"): return False
        for bb in (self.st.setdefault("pr_batches", {}) or {}).values():
            if branch in bb.get("branches", []): return False
        return True

    def _pr_repo(self, repo, reconcile_only=False):
        """One repo's batch PR: open it, review the exact head, wait for checks, merge it, update the local checkout.
        reconcile_only only records or clears an existing batch (merged/closed PR, finished review) and never opens or merges."""
        root, st = self.root, self.st
        batches = st.setdefault("pr_batches", {})
        rp = os.path.realpath(repo)
        upstream = _upstream(repo)
        name = pathlib.Path(repo).name
        dflt = upstream.split("/", 1)[1] if "/" in upstream else upstream
        b = batches.get(rp)
        if b is None:
            if reconcile_only: return
            elig = [it for it in self.by_repo.get(repo, []) if self._pr_eligible(repo, it, upstream)]
            if not elig: return
            b = self._pr_open(repo, name, dflt, upstream, elig, batches)
            if b is None: return
        self._pr_step(repo, name, dflt, upstream, b, reconcile_only=reconcile_only)

    def _pr_open(self, repo, name, dflt, upstream, elig, batches):
        name = id_name(name)
        root, st = self.root, self.st
        branches = sorted({it[0] for it in elig}, key=lambda br: int(git(repo, "log", "-1", "--format=%ct", br) or 0) or 0)
        seq = st["pr_seq"] = st.get("pr_seq", 0) + 1
        head = f"trainpr-{name}-{seq}"
        wt = root / "work" / f"trainpr-{name}-{seq}"
        err = _worktree(repo, wt, upstream)
        if err:
            self.results.append(f"{name} trainpr {head}: worktree failed {err[-60:]}")
            return None
        tid_of = {it[0]: f"lane/{_base_tid(it[1], root)}-train" for it in elig}
        ok = True
        for br in branches:
            rc, o = _g(wt, "merge", "--no-ff", "-q", "-m", f"stack {br}", tid_of[br])
            if rc:
                ok = False
                self.results.append(f"{name} trainpr {head}: stack merge of {br} failed {o[-80:]}")
                _g(wt, "reset", "-q", "--hard", upstream)
                break
        headsha = git(wt, "rev-parse", "HEAD") if ok else ""
        if ok and _g(wt, "diff", "--quiet", upstream, "HEAD")[0] == 0:
            ok = False
            self.results.append(f"{name} trainpr {head}: no change against {upstream}")
        if ok:
            _g(repo, "branch", "-f", head, headsha)
            rc, o = _g(repo, "push", "-q", "-u", "origin", head)
            if rc:
                ok = False
                self.results.append(f"{name} trainpr {head}: push failed {o[-80:]}")
        if not ok:
            if git(repo, "rev-parse", "--verify", "-q", head): _g(repo, "branch", "-D", head)
            if wt.exists(): _g(repo, "worktree", "remove", "--force", str(wt))
            return None
        title = f"swarm land {len(branches)} tested branch(es): {', '.join(b[:60] for b in branches[:5])}"
        body = "Batch of tested READY branches landed by the merge train.\nBranches:\n" + "\n".join(f"- {b}" for b in branches)
        rc, out = self._gh(repo, "pr", "create", "--head", head, "--base", dflt, "--title", title[:200],
                          "--body", body)
        m = re.search(r"pull/(\d+)", out or "")
        number = m.group(1) if m else ""
        if rc:
            self.results.append(f"{name} trainpr {head}: PR create failed {out[-120:]}")
            if git(repo, "rev-parse", "--verify", "-q", head): _g(repo, "branch", "-D", head)
            if wt.exists(): _g(repo, "worktree", "remove", "--force", str(wt))
            return None
        b = dict(id=f"trainpr-{name}-{seq}", head=head, sha=headsha, branches=branches, pr=number or head,
                 dflt=dflt, upstream=upstream, step="review", fam=f"trainpr-{name}-{headsha[:8]}", wt=str(wt))
        batches[os.path.realpath(repo)] = b
        mb = git(repo, "merge-base", upstream, headsha)
        rid = fit_id("rv-", b["fam"])
        text = (f"cwd: {wt}\nlane: any\npri: 6\nrepo: {repo}\ncommit: {headsha}\n"
                f"Independent review of commits {mb[:10] if mb else 'HEAD'}..HEAD in this repo: the batch PR {head} of tested READY branches "
                f"{', '.join(branches)}, each reviewed and tested on its own, not as this merged batch (the merged tree itself has not been tested as a whole); before any land verdict re-test the merged tree (whole suite via boxrun) plus the public export check on it, and grep the merge for redefinitions of names main already defines. Review only: do not merge or push.\n" + history.RV_ASK)
        _enqueue(root, rid, text)
        self.results.append(f"{name} trainpr {head}: PR {b['pr']} open (branches {', '.join(branches)})")
        return b

    def _pr_view(self, repo, sel):
        """The GitHub PR's state and mergeability, {} when gh cannot answer."""
        rc, out = self._gh(repo, "pr", "view", sel, "--json", "state,mergeable")
        if rc: return {}
        try: got = json.loads(out)
        except ValueError: return {}
        return got if isinstance(got, dict) else {}

    def _pr_clear(self, repo, b):
        """Forget a batch PR that cannot land, removing its worktree so the next pass retests and opens a fresh batch."""
        self.st.setdefault("pr_batches", {}).pop(os.path.realpath(repo), None)
        wt = pathlib.Path(b.get("wt") or "")
        if wt.exists(): _g(repo, "worktree", "remove", "--force", str(wt))

    def _pr_merged(self, repo, name, dflt, upstream, b, sel):
        """Record a batch PR merged on GitHub: mark its branches merged, fast-forward the local checkout and clear the batch."""
        root, st, head = self.root, self.st, b["head"]
        _g(repo, "fetch", "-q", "origin", dflt)
        rc2, o2 = _g(repo, "merge", "--ff-only", "-q", f"origin/{dflt}")
        merged_sha = git(repo, "rev-parse", upstream)
        for branch in b["branches"]:
            _set(st, branch, state="merged", note=f"merged via batch PR {head}", train=head, sha=merged_sha[:12])
            _append_landed(root, branch, repo, tip=b["sha"], main=upstream)
            self.say(name, branch, f"merged via batch PR {sel} ({head})")
        if rc2:
            self.results.append(f"{name} trainpr {head}: merged on origin, local checkout update failed {o2[-80:]}")
        else:
            self.results.append(f"{name} trainpr {head}: merged, local checkout at {merged_sha[:12]}")
        self._pr_clear(repo, b)

    def _pr_step(self, repo, name, dflt, upstream, b, reconcile_only=False):
        root, st = self.root, self.st
        head, sel = b["head"], b["pr"]
        step = b.get("step", "review")
        view = self._pr_view(repo, sel)   # GitHub state is read at every step, not only at checks
        state = (view.get("state") or "").upper()
        if state == "MERGED":
            self._pr_merged(repo, name, dflt, upstream, b, sel)
            return
        if state == "CLOSED":
            self.results.append(f"{name} trainpr {head}: PR {sel} closed unmerged, batch cleared")
            self._pr_clear(repo, b)
            return
        if step == "review":
            verdict = _rd.verdict("rv", b["fam"], root)
            if verdict in ("", "none"):
                if _brief_done(root, fit_id("rv-", b["fam"])):
                    self.results.append(f"{name} trainpr {head}: review ended without a verdict, batch cleared")
                    self._pr_clear(repo, b)
                    return
                self.results.append(f"{name} trainpr {head}: awaiting its review")
                return
            if verdict != "land":
                self.results.append(f"{name} trainpr {head}: review {verdict}, batch dropped")
                self._pr_clear(repo, b)
                for branch in b["branches"]:
                    _park(st, repo, upstream, branch, branch, True, 1, name)
                    _set(st, branch, note=f"batch PR review {verdict}")
                    self.say(name, branch, f"parked (batch PR review {verdict})")
                return
            if reconcile_only: return
            b["step"] = "checks"
        if reconcile_only: return
        if b.get("step") == "checks":
            rc, out = self._gh(repo, "pr", "checks", sel)
            view = self._pr_view(repo, sel)
            state = (view.get("state") or "").upper()
            if state == "MERGED":
                self._pr_merged(repo, name, dflt, upstream, b, sel)
                return
            if state == "CLOSED":
                self.results.append(f"{name} trainpr {head}: PR {sel} closed unmerged, batch cleared")
                self._pr_clear(repo, b)
                return
            if rc != 0 and "no checks reported" not in (out or "").lower():
                self.results.append(f"{name} trainpr {head}: checks not green yet")
                return
            if (view.get("mergeable") or "").upper() == "CONFLICTING":
                self.results.append(f"{name} trainpr {head}: PR {sel} conflicts, batch cleared")
                self._pr_clear(repo, b)
                return
            b["step"] = "merge"
        for held_br in b["branches"]:
            h = self._page_hold(repo, held_br, upstream)
            if h:
                self.results.append(f"{name} trainpr {head}: held branch {held_br} by {h['owner']}: {h['why']}, not merged")
                return
        rc, out = self._gh(repo, "pr", "merge", sel, "--merge", "--match-head-commit", b["sha"],
                          "--subject", "Merge " + ", ".join(b["branches"]), "--body", "Tested: train pass")
        if rc != 0:
            view = self._pr_view(repo, sel)
            state = (view.get("state") or "").upper()
            if state == "MERGED":
                self._pr_merged(repo, name, dflt, upstream, b, sel)
                return
            if state == "CLOSED" or (view.get("mergeable") or "").upper() == "CONFLICTING":
                self.results.append(f"{name} trainpr {head}: merge failed ({state or 'conflict'}), batch cleared")
                self._pr_clear(repo, b)
                return
            self.results.append(f"{name} trainpr {head}: merge failed {out[-80:]}")
            return
        self._pr_merged(repo, name, dflt, upstream, b, sel)

    def pr_flow(self, reconcile_only=False):
        holds = _active_holds(self.cfg.get("hold", []), self.now)
        batches = self.st.get("pr_batches", {}) or {}
        repos = list(dict.fromkeys([*self.by_repo, *(p for p in batches if os.path.isdir(p))]))
        for repo in repos:
            rp = os.path.realpath(repo)
            if rp not in self.pr_only: continue
            has_batch = rp in batches
            blocked = bool(holds.get(rp) or self._pr_barred(repo) or not _upstream(repo))
            if blocked and not has_batch: continue   # held/barred repos open no new PR or merge, but an existing batch is still reconciled
            if reconcile_only and not has_batch: continue
            try:
                self._pr_repo(repo, reconcile_only=reconcile_only or blocked)
            except Exception as e:   # a failed batch PR never blocks the rest of the pass
                self.results.append(f"trainpr {pathlib.Path(repo).name}: {type(e).__name__} {e}")

    def finish(self):
        root, st, results, stats = self.root, self.st, self.results, self.stats
        st["updated"] = self.now
        st["last_pass"] = stats
        _save(root, st)
        _write_landing(root, results)
        merged = [r for r in results if ": merged " in r]
        if merged:   # the merge is final and on disk: archive what it proved
            try:
                _ARCHIVE(root, {r.split(": merged ")[0].split()[-1] for r in merged})
            except Exception as exc: logging.getLogger(__name__).debug("archive failed: %s", type(exc).__name__)
        # merged/empty used to stay READY until a later pass actually merged something else
        closed = {b for b, v in st.get("branches", {}).items() if isinstance(v, dict) and v.get("state") in ("merged", "empty")}
        ready_now = landing_state.ready_set(root)
        fresh = getattr(self, "fresh_ready", None)
        gone = ready_now - fresh if fresh is not None else set()   # merged outside the train, dropped, or no longer reviewed
        if merged or closed & ready_now or gone:
            try: _rd.save_table(root, self.cfg)
            except Exception as exc: logging.getLogger(__name__).debug("ready table save failed: %s", type(exc).__name__)
        _sandbox_drain()
        tail = f"briefs spawned {stats['spawned']}, briefs folded {stats['folded']}, briefs cached {stats['cached']}"
        return (f"train: {len(results)} branches; " + "; ".join(results) if results else "train: nothing READY") + f" [{tail}]"

def run_pass(root, cfg=None, now=None, only_repo=None, only_branch=None):
    now = time.time() if now is None else now
    if cfg is None: cfg = _ROUTING_LOAD().get("landing", {})
    cfg = cfg if isinstance(cfg, dict) else {}
    with proof.ref_pass():   # one git-read cache for the whole pass: repeats reuse the first answer
        return _run_pass(root, cfg, now, only_repo, only_branch)


def _run_pass(root, cfg=None, now=None, only_repo=None, only_branch=None):
    p = Pass(root, cfg, now)
    with _read_cache():
        _refresh_tested(root, p.st, only_repo, only_branch)
        p.mark("refresh")
        p.gather(only_repo, only_branch)
        p.mark("gather")
        p.run()
        out = p.finish()
        p.mark("finish")
        p.log_phases()
    return out


def run_tick(root=None, cfg=None, now=None, dry=False, only_repo=None, only_branch=None, wait=0):
    root = pathlib.Path(root or ROOT)
    if dry:
        return "dry: unchanged"
    with open(root / ".train.lock", "w") as lock:   # the kernel drops it when the process dies
        deadline = time.monotonic() + max(0, float(wait or 0))
        while True:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except OSError:
                if time.monotonic() >= deadline: return "train: skipped, another pass is running"
                time.sleep(0.25)
        return run_pass(root, cfg, now, only_repo, only_branch)
