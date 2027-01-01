"""The done-but-not-landed count shown by swarm pulse and swarm status, and `swarm unlanded`."""
from __future__ import annotations
import logging

import datetime as dt
import functools
import os
import pathlib
import re
import sys
import time

from swarm.core import brief as brief_core, config, history as sr, telemetry
from swarm.core import state as core_state
from swarm.core.landing import archive, proof, ready, review, state as landing_state

from .reports import iso_minute, parse_ts

HEADER = ("id", "repo", "branch", "age", "verdict", "reason")
ROWS_FILE = "unlanded_rows.json"
ROWS_TTL = 600
CHERRY_PICKED = re.compile(r"(?m)^[ \t]*\((?:cherry[- ]picked from commit )([0-9a-f]{7,40})\)[ \t]*$")


def _review_dropped(root, job, sha):
    """True when the newest review verdict for this exact commit is drop."""
    root, pat = pathlib.Path(root), re.compile(rf"rv2?-{re.escape(job)}(?:-cont|-retry|-rq|-nodiff)*")
    stems = set()
    for d in ("done", "queue-merged"):
        names = ready.listing(root / d)
        for pre in ("rv-", "rv2-"):
            stems.update(n[:-3] for n in ready.starting(names, f"{pre}{job}") if n.endswith(".md") and pat.fullmatch(n[:-3]) and brief_core.same_commit(ready._reads(root, n[:-3]), sha))
    if not stems: return False
    out, states, logs = root / "out", ready._log_states(root), []
    names = ready.listing(out)
    for pre in ("rv-", "rv2-"):
        for n in ready.starting(names, f"{pre}{job}"):
            if not n.endswith(".log") or n.endswith(".box.log") or n.split(".")[0] not in stems: continue
            job_id, _, lane = n[:-4].partition(".")
            if (st := states.get((job_id, lane))) is not None and st not in ready.OK_END: continue
            if (v := ready.parse_verdict(ready._log_text(out / n))) not in ("land", "fix", "drop"): continue
            try: logs.append(((out / n).stat().st_mtime, v))
            except OSError: pass
    return bool(logs) and max(logs)[1] == "drop"


def _review_owner(root, tid):
    """True when the brief for tid (or its base continuation) carries review: owner: only its owner lands it."""
    return brief_core.brief_review(root, tid) == "owner"


def _age(now, stamp):
    t = parse_ts(stamp)
    return f"{(now - t).total_seconds() / 3600:.1f}h" if t else "?"


def _verdict(root, job):
    """Newest review verdict for job ('land', 'fix', 'drop', or 'none'); 'fix' stays distinct from 'drop'."""
    root = pathlib.Path(root); names, best = ready.listing(root / "out"), (0, "none")
    states = ready._log_states(root)
    for pre in ("rv", "rv2"):
        for n in ready.starting(names, f"{pre}-{job}"):
            if not n.endswith(".log") or n.endswith(".box.log"): continue
            if not re.fullmatch(rf"{pre}-{re.escape(job)}(?:-cont|-retry|-rq|-nodiff)*\..*\.log", n): continue
            jid, _, lane = n[:-4].partition(".")
            if (st := states.get((jid, lane))) is not None and st not in ready.OK_END: continue
            if (v := review.parse_verdict(ready._log_text(root / "out" / n))) not in ("land", "fix", "drop"): continue
            try: t = (root / "out" / n).stat().st_mtime
            except OSError: continue
            if t > best[0]: best = (t, v)
    return best[1]


def _current_verdict(root, job, name, pairs):
    """Newest review verdict, unless a land verdict reads an older state of the branch than its present tip."""
    v = _verdict(root, job)
    if v != "land": return v
    checked = False
    for r, f in pairs:
        if not proof.lane_ref(r, name): continue
        checked = True
        vs, _ = ready.standing(r, f["main"], name, job, root)
        if "land" in vs: return v
    return "stale" if checked else v


def _same_subject_and_author_every_commit(repo, main_sha, tip):
    """True when every commit of main..tip has a main commit with the same subject and author time."""
    ids = landing_state.main_identities(repo, main_sha)
    if not ids: return False
    rc, out = landing_state.git_output(repo, "log", "--format=%at %s", f"{main_sha}..{tip}", timeout=60, errors="replace")
    if rc: return False
    mine = [tuple(l.split(" ", 1)) for l in out.splitlines() if " " in l]
    return bool(mine) and all(m in ids for m in mine)


def _repo_name(repo):
    return os.path.basename(str(repo).rstrip("/"))


def _repo_match(path, repo):
    """True when path is the repo named by --repo (basename, or the real path for a path argument)."""
    if not repo: return True
    if "/" not in repo: return _repo_name(path) == repo
    return os.path.realpath(path) == os.path.realpath(os.path.expanduser(repo))


def _checkout(cache, cwd):
    """The git common-dir parent of cwd, i.e. the repo a worktree belongs to."""
    if cwd not in cache:
        rc, out = landing_state.git_output(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=30)[:2]
        cache[cwd] = str(pathlib.Path(out.strip()).parent) if rc == 0 and out.strip() else None
    return cache[cwd]


_UNSET = object()


def _parse_merge_results(out, n):
    """[(clean, tree, has_messages)] for n merge-tree --stdin results, or None when the output is not what we understand."""
    fields, got, i = out.split("\0"), [], 0
    while i < len(fields):
        if fields[i] == "" and i == len(fields) - 1: break
        if fields[i] not in ("0", "1") or i + 1 >= len(fields): return None
        flag, tree, i = fields[i], fields[i + 1], i + 2
        extra = False
        while i < len(fields) and fields[i] != "":
            extra, i = True, i + 1
        if i < len(fields): i += 1
        got.append((flag, tree, extra))
    return got if len(got) == n else None


class _RepoScan:
    """One repo's reads batched for a single unlanded pass; None from a method means fall back to the per-item proof."""
    def __init__(self, root, repo, f):
        self.root, self.repo, self.f, self.main = root, repo, f, f["main"]
        self._resolved, self._graph, self._done, self._same, self._tree = {}, {}, set(), {}, None
        self._graph_ok = True

    def resolve(self, names):
        names = list(dict.fromkeys(n for n in names if n))
        missing = [n for n in names if n not in self._resolved]
        if missing:
            got = proof.revs(self.repo, missing)
            for n in missing: self._resolved[n] = got.get(n, "")
        return {n: self._resolved[n] for n in names}

    def load_graph(self, tips):
        tips = [t for t in dict.fromkeys(tips) if t and t not in self._done]
        if not tips: return self._graph_ok
        if not self._graph_ok: return False
        args = ["log", "--no-renames", "--numstat", "--format=%x1e%H%x09%P%x09%at%x09%s", self.main]
        args += [f"{self.main}..{t}" for t in tips]
        rc, out = landing_state.git_output(self.repo, *args, timeout=120, errors="replace", strip=False)
        if rc:
            self._graph_ok = False; return False
        for block in out.split("\x1e"):
            if not block: continue
            lines = block.split("\n")
            parts = lines[0].split("\t", 3)
            if len(parts) != 4 or not re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
                self._graph_ok = False; return False
            sha, par, at, subj = parts
            self._graph[sha] = (par.split(), (at, subj), "\n".join(lines[1:]).strip())
        self._done.update(tips)
        return True

    def commits(self, full):
        if not full or not self._graph_ok: return None
        if full in self.f["parents"]: return []
        seen, todo, out = set(), [full], []
        while todo:
            c = todo.pop()
            if c in seen or c in self.f["parents"]: continue
            got = self._graph.get(c)
            if got is None: return None
            seen.add(c); out.append(c); todo.extend(got[0])
        return out

    def main_ids(self):
        return landing_state.main_identities(self.repo, self.main)

    def identity_ok(self, full):
        commits = self.commits(full)
        if commits is None: return None
        ids = self.main_ids()
        if not ids: return False
        return bool(commits) and all(self._graph[c][1] in ids for c in commits)

    def copied(self, full):
        commits = self.commits(full)
        if commits is None: return None
        if not commits: return None
        mine = [b for c in commits if len(p := self._graph[c][0]) <= 1 and (b := self._graph[c][2])]
        theirs = proof._main_numstats(self.repo, self.main)
        if mine and theirs is not None and not theirs.issuperset(proof._digests(mine)): return False
        return None

    def prep_same_trees(self, fulls):
        need = [t for t in dict.fromkeys(fulls) if t and t not in self._same]
        if not need: return
        if self._tree is None: self._tree = proof._tree(str(self.repo), self.main) or ""
        if not self._tree: return
        inp = "".join(f"{self.main} {t}\n" for t in need)
        r = landing_state.run_git(self.repo, "merge-tree", "--write-tree", "--stdin", input=inp, timeout=120, errors="replace")
        if r is None or r.returncode != 0: return
        got = _parse_merge_results(r.stdout, len(need))
        if got is None: return
        for t, (flag, tree, extra) in zip(need, got):
            self._same[t] = flag == "1" and not extra and tree == self._tree

    def same_tree(self, full):
        if not full: return False
        return self._same.get(full)

    def branch_files(self, branch, main):
        if main != self.main: return None
        tip = self._resolved.get(branch, "")
        commits = self.commits(tip)
        if commits is None: return None
        if not commits: return []
        if len(commits) == 1:
            parents, _, body = self._graph[commits[0]]
            if len(parents) <= 1:
                return [p[2] for line in body.splitlines() if len(p := line.split("\t", 2)) == 3]
        return None


def _done_unlanded(root, now, last=None, after_h=6, days=3, every_s=3600, cwd_cache=None, repo=None):
    """Build jobs that ended ok with a commit after_h to days ago whose work main does not hold (core.landing.proof.done_gaps).
    Git takes tens of seconds, so last (the tick state's copy of the previous answer) is reused for every_s. Rows the ledger
    marks landed, and jobs an earlier count found on main, are not re-read. Not counted: jobs that rebase, review or land another job's
    work (that job is counted itself), repos nobody owns, branches archived with no live head (closed as landed or dropped),
    report-only branches (the train never merges report files), branches recorded in dropped.tsv, and jobs whose newest review
    verdict for that commit is drop. Work main holds under another sha (same_tree or copied) is landed. A job whose cwd is gone (a
    removed worktree) is checked in every known repo holding its commit, and counts as landed if any has it on main. Scratch
    scan/report copies (self-improve folders, stage copies whose owner applies the diff) are not landable and are not unread.
    unread counts jobs with no brief, or a commit no repo here holds or can read.
    Returns the summary, its rows, the facts of the repos read and the dropped jobs."""
    last = last or {}
    if 0 <= now.timestamp() - last.get("at", 0) < every_s: return last, [], {}, set()
    landed_before = set(last.get("landed", ()))
    con = telemetry.open_ro(root=root)
    try: raw = con.execute("SELECT job, coalesce(head_sha,''), coalesce(base_sha,''), max(coalesce(landed,0)), max(ended) FROM jobs WHERE coalesce(success,ok)=1 AND brief_type='build' AND ended>=? AND ended<=? GROUP BY job",
                           (iso_minute(now - dt.timedelta(days=days)), iso_minute(now - dt.timedelta(hours=after_h)))).fetchall()
    finally: con.close()
    ended = {r[0]: r[4] for r in raw}
    found = proof.done_found([r[:4] for r in raw], sr.status_file(root))
    dropped = {r.job_id for r in sr.latest_by_id(sr.status_file(root)).values() if r.status == "dropped"}
    dropped_branches = sr.dropped_branches(root)
    repos, todo, gone, unread = (cwd_cache if cwd_cache is not None else {}), {}, [], 0
    seen = landed_before & {f"{job} {sha}" for job, sha, _landed in found}   # jobs out of the window are forgotten
    def checkout(cwd): return _checkout(repos, cwd)
    def not_landable(cwd):
        return ready.throwaway_repo(cwd) or bool(re.search(r"/\.sessions/[^/]+/stage/", os.path.normpath(cwd or "")))
    for job, sha, landed in found:
        if landed or job in dropped or f"{job} {sha}" in seen or landing_state.OPERATIONAL.match(job): continue
        if _review_owner(root, job): continue
        if _review_dropped(root, job, sha): continue
        if f"lane/{job}-swarm" in dropped_branches: continue
        try: cwd = re.search(r"^cwd:\s*(\S+)", (pathlib.Path(root) / "done" / f"{job}.md").read_text(errors="replace"), re.M)[1]
        except (OSError, TypeError): unread += 1; continue
        if not_landable(cwd): continue
        if found_repo := checkout(cwd):
            if _repo_match(found_repo, repo): todo[job, sha] = [found_repo]
        else: gone.append((job, sha))
    if gone:
        scratch = os.path.realpath(root) + os.sep   # review clones under the swarm root are not where work lands
        known = {r for d in archive.configured_repos(root) if (r := checkout(d)) and not os.path.realpath(r).startswith(scratch) and _repo_match(r, repo)}
        held = {r: proof.revs(r, [sha for _, sha in gone]) for r in sorted(known)}
        for job, sha in gone:
            if hits := [r for r in held if sha in held[r]]: todo[job, sha] = hits
            else: unread += 1
    rows, read, unowned = [], {}, config.unowned()
    scans, grouped = {}, {}
    for (job, sha), where in todo.items():
        for r in where:
            if os.path.basename(r) not in unowned and _repo_match(r, repo): grouped.setdefault(r, []).append((job, sha))
    for r, entries in grouped.items():
        if r not in read: read[r] = proof.done_facts(r, config.default_branch(r), root)
        f = read[r]
        if f is None: continue
        sc = _RepoScan(root, r, f)
        names = [n for job, sha in entries for n in (sha, f"lane/{job}-swarm")]
        sc.resolve(names)
        sc.load_graph([t for t in sc._resolved.values() if t])
        sc.prep_same_trees(list(dict.fromkeys(sc._resolved.get(sha, "") for _, sha in entries)))
        scans[r] = sc
    for (job, sha), where in todo.items():
        if not (where := [r for r in where if os.path.basename(r) not in unowned and _repo_match(r, repo)]): continue
        for pr in where:
            if pr not in read: read[pr] = proof.done_facts(pr, config.default_branch(pr), root)
        pairs = [(r, read[r]) for r in where if read[r] is not None]
        if not pairs: unread += 1; continue
        facts = [f for _, f in pairs]
        name = f"lane/{job}-swarm"
        if all(name in f["archived"] and "refs/heads/" + name not in f["heads"] for f in facts): continue
        if any(_train_report_only(root, r, name, f["main"], job, files=(scans[r].branch_files(name, f["main"]) if r in scans else None)) for r, f in pairs): continue
        counted = True
        for r, f in pairs:
            sc = scans.get(r)
            full = sc._resolved.get(sha, "") if sc is not None else None
            if "merge" not in proof.done_gaps(f, [job], sha, full=full if sc is not None else None): counted = False; break
            st = sc.same_tree(full) if sc is not None else None
            if (proof.same_tree(r, f["main"], sha) if st is None else st) or (
                    (False if sc is not None and sc.copied(full) is False else bool(proof.copied(r, sha, f["main"])))):
                counted = False; break
            ss = sc.identity_ok(full) if sc is not None else None
            if (_same_subject_and_author_every_commit(r, f["main"], sha) if ss is None else ss): counted = False; break
        if not counted: seen.add(f"{job} {sha}"); continue
        v = _current_verdict(root, job, name, pairs)
        rows.append(dict(id=job, repo=os.path.basename(pairs[0][0]), branch=name, age=_age(now, ended.get(job, "")), verdict=v,
                         reason={"fix": "review asks for fix", "land": "verdict land, not merged", "stale": "stale review verdict"}.get(v, "no landed proof")))
    return dict(n=len(rows), unread=unread, after_h=after_h, at=now.timestamp(), landed=sorted(seen)), rows, read, dropped


def done_unlanded(root, now, last=None, after_h=6, days=3, every_s=3600):
    """The count of `_done_unlanded` alone."""
    return _done_unlanded(root, now, last, after_h, days, every_s)[0]


def done_unlanded_line(d):
    return f"done but not landed after {d['after_h']} h: {d['n']}" + (f" ({d['unread']} not checked: no brief, repo or commit found here)" if d["unread"] else "")


def _report_path(p):
    """True for paths that are notes or reports, not code: docs/tests/markdown, the landing report patterns, and report named note files in common formats."""
    return bool(core_state.NOT_CODE.search(p) or landing_state.REPORT_FILE.search(p) or landing_state.REPORT_DIFF.search(p)
                or re.search(r"(?:^|/)(?:REVIEW(?:[-_][^/]*)?|(?:LAND[-_])?REPORT[^/]*|AUDIT[-_][^/]*|review\.notes)\.(?:md|txt|json|log|csv|tsv|html|pdf)$", p, re.I))


def _train_report_only(root, repo, branch, main, job, files=_UNSET):
    """Report-only by the train's own rule, brief included: what the train skips as report-only is not unlanded work."""
    from swarm.core.landing import branch as land_branch
    tid = land_branch._base_tid(job, root)
    brief = landing_state.brief_text(root, tid)
    if files is not _UNSET and files is not None:
        if files and all(landing_state.REPORT_FILE.search(f) for f in files): return True
        if not config.WRITES_NOTHING.search(brief or ""): return False
    return land_branch._report_only_branch(repo, branch, main, (), brief)


def _report_only_path(repo, branch, main, files=_UNSET):
    if files is _UNSET or files is None: files = landing_state._changed_files(repo, branch, main)
    return bool(files) and all(_report_path(p) for p in files)


def _ported_to_main(f):
    """The commits a main message records as cherry-picked from (git cherry-pick -x), reverted ones included: a land by hand settles the branch."""
    if "_ported" not in f:
        f["_ported"] = {sha for msg in f.get("message", {}).values() for sha in CHERRY_PICKED.findall(msg or "")}
    return f["_ported"]


def _rv_commits(repo, f, br, build, scan=None):
    """br's own code commits (not the build's) that main holds neither as they are nor as a copy, by patch, by author time
    and subject on main or on the build lane, or by a main cherry-pick trailer naming them."""
    built = f"refs/heads/{build}" if f"refs/heads/{build}" in f["heads"] else (f["archived"].get(build) or ("",))[0]
    def git(*a): return landing_state.git_output(repo, *a)[:2]
    if scan is not None and scan._graph_ok:
        bt = scan._resolved.get(built, "") if built else ""
        built_commits = set(scan.commits(bt) or ()) if built else set()
        if not built or built_commits or scan.commits(bt) == []:
            rc, ch = git("cherry", f["main"], br)
            lines = [l.split(None, 1) for l in (ch or "").splitlines() if l.strip()] if rc == 0 else []
            plus = [p[1].split()[0] for p in lines if len(p) > 1 and p[0] == "+"][::-1]
            if rc == 0 and all(c in scan._graph for c in plus):
                ids = set(scan.main_ids() or ()) | {scan._graph[c][1] for c in built_commits}
                ported = _ported_to_main(f)
                own = []
                for c in plus:
                    parents, ident, body = scan._graph[c]
                    if len(parents) > 1 or c in built_commits or ident in ids or c in ported: continue
                    files = [p[2] for line in body.splitlines() if len(p := line.split("\t", 2)) == 3]
                    if any(not _report_path(p) for p in files): own.append(c)
                return own
    rc, out = git("log", "--cherry-pick", "--right-only", "--no-merges", "--no-renames", "--name-only",
                  "--format=%x1e%H%x09%at %s", f"{f['main']}...{br}", *(["^" + built] if built else []))
    if rc: return []
    ids = set((scan.main_ids() if scan is not None else landing_state.main_identities(repo, f["main"])) or ())
    if built:
        bt = scan._resolved.get(built, "") if scan is not None else ""
        commits = scan.commits(bt) if scan is not None and bt else None
        if commits is not None:
            ids |= {scan._graph[c][1] for c in commits}
        else:
            ids |= set(landing_state.main_identities(repo, f"{f['main']}..{built}") or ())   # a port onto the build lane (same author time and subject)
    ported = _ported_to_main(f)
    own = []
    for block in out.split("\x1e"):
        if not block.strip(): continue
        head = block.split("\n", 1)[0]
        if "\t" not in head: continue
        c, meta = head.split("\t", 1)
        if not meta or tuple(meta.split(" ", 1)) in ids or c in ported: continue
        files = None
        if scan is not None and c in scan._graph:
            parents, _, body = scan._graph[c]
            if len(parents) <= 1:
                files = [p[2] for line in body.splitlines() if len(p := line.split("\t", 2)) == 3]
        if files is None: files = git("diff-tree", "--no-commit-id", "--name-only", "-r", c)[1].splitlines()
        if any(not _report_path(p) for p in files): own.append(c)
    rc, ch = git("cherry", f["main"], br)
    proven = {l.split()[1] for l in (ch or "").splitlines() if l.startswith("- ")} if rc == 0 else set()
    return [c for c in own if c not in proven]


def _rv_rows(root, now, read, dropped, checkout, days=3, repo=None):
    """Reviewer branches an hour to days old whose own code commits main does not have."""
    out, unowned, dropped_branches = [], config.unowned(), sr.dropped_branches(root)
    scratch, repos = os.path.realpath(root) + os.sep, list(read)
    for d in archive.configured_repos(root):
        if (r := checkout(d)) and not os.path.realpath(r).startswith(scratch) and os.path.basename(r) not in unowned and r not in repos:
            repos.append(r)
    for found in sorted(repos):
        if os.path.basename(found) in unowned or not _repo_match(found, repo): continue
        rp = found
        cand = []
        for l in landing_state.git_output(rp, "for-each-ref", "--format=%(committerdate:unix) %(refname:short)", "refs/heads/lane/rv*")[1].splitlines():
            ts, br = l.split(" ", 1)
            tid = br.removeprefix("lane/").removesuffix("-swarm")
            job = re.sub(r"^rv2?-|(?:-(?:cont|retry|rq|nodiff))+$", "", tid)
            if not 3600 <= now.timestamp() - int(ts) <= days * 86400 or not re.match(r"rv2?-", tid) or br in dropped_branches or tid in dropped or job in dropped: continue
            cand.append((int(ts), br, tid, job))
        if not cand: continue
        ids = [tid for _, _, tid, _ in cand]
        try:
            con = telemetry.open_ro(root=root)
            try:
                landed = {}
                for job, head in con.execute(f"SELECT job, coalesce(head_sha,'') FROM jobs WHERE coalesce(landed,0)=1 AND job IN ({','.join('?' * len(ids))})", ids):
                    landed.setdefault(job, set()).add(head)
            finally:
                con.close()
        except Exception:
            landed = {}
        f = read[rp] if rp in read else (proof.done_facts(rp, "main", root) or proof.done_facts(rp, "master", root))
        if f is None: continue
        sc = _RepoScan(root, rp, f)
        builds = {}
        names = []
        for ts, br, tid, job in cand:
            build = f"lane/{job}-swarm"
            built = f"refs/heads/{build}" if f"refs/heads/{build}" in f["heads"] else (f["archived"].get(build) or ("",))[0]
            builds[br] = built
            names += [br] + ([built] if built else [])
        if names:
            sc.resolve(names)
            sc.load_graph([t for t in sc._resolved.values() if t])
            sc.prep_same_trees([sc._resolved.get(br, "") for _, br, _, _ in cand])
        for ts, br, tid, job in cand:
            if f.get("main") and _report_only_path(rp, br, f["main"], files=sc.branch_files(br, f["main"])): continue
            if f.get("main"):
                st = sc.same_tree(sc._resolved.get(br, ""))
                if proof.same_tree(rp, f["main"], br) if st is None else st: continue
            if tid in landed:
                heads = landed[tid] - {""}
                head = sc._resolved.get(br, "")
                if not heads or head in heads: continue
            if not (own := _rv_commits(rp, f, br, f"lane/{job}-swarm", scan=sc)): continue
            out.append(dict(id=tid, repo=os.path.basename(rp), branch=br, age=f"{(now.timestamp() - ts) / 3600:.1f}h", verdict=_verdict(root, job),
                            reason=f"reviewer's own code not on main: {len(own)} commit{'s' * (len(own) > 1)}, last {own[0][:9]}"))
    return out


def unlanded_rows(root, now=None, repo=None):
    """Rows behind the done-unlanded count, plus reviewer branches with unmerged code commits; repo limits the scan to one repo."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cache = {}
    with proof.ref_pass():
        _sum, rows, read, dropped = _done_unlanded(root, now, cwd_cache=cache, repo=repo)
        return sorted([*rows, *_rv_rows(root, now, read, dropped, lambda cwd: _checkout(cache, cwd), repo=repo)], key=lambda r: (r["repo"], r["id"]))


def render(rows):
    print("\t".join(HEADER))
    for r in rows: print("\t".join(str(r[k]) for k in HEADER))


def _stored_rows(path, now):
    d = landing_state.json_read(path, None)
    if not isinstance(d, dict) or not isinstance(d.get("rows"), list) or not all(isinstance(r, dict) for r in d["rows"]): return None
    at = d.get("at")
    if not isinstance(at, (int, float)) or at < 0 or at > now + 5: return None
    return d["rows"], max(0.0, now - at)


def listed_branches(root, tid):
    """Branches the stored `swarm unlanded` scans list under id tid (any scan age; `swarm unlanded --fresh` refreshes them)."""
    root = pathlib.Path(root)
    return {r["branch"] for p in [root / ROWS_FILE, *root.glob("unlanded_rows-*.json")] for r in ((_stored_rows(p, time.time()) or ([],))[0])
            if r.get("id") == tid and r.get("branch")}


def _cached_rows(path, now):
    got = _stored_rows(path, now)
    if got is None or got[1] >= ROWS_TTL: return None
    return got


def _scan_store(root, state, repo):
    try: rows = unlanded_rows(root, repo=repo) if repo else unlanded_rows(root)
    except Exception as e:
        try: landing_state.json_write(pathlib.Path(state).with_name(".unlanded_error.json"), {"at": time.time(), "error": str(e)})
        except OSError: pass
        raise
    landing_state.json_write(state, {"at": time.time(), "rows": rows})
    try: pathlib.Path(state).with_name(".unlanded_error.json").unlink(missing_ok=True)
    except OSError: pass
    return rows


def _scan_in_background(root, state, repo):
    """Detach one scan so callers return at once; the cache lock keeps two callers from scanning twice."""
    lock_path = pathlib.Path(root) / ".unlanded.lock"
    held = landing_state.try_lock(lock_path)
    if held is None: return False
    try: pid = os.fork()
    except OSError:
        held.close()
        return False
    if pid == 0:
        try:
            os.setsid()
            if os.fork() > 0: os._exit(0)
            fd = os.open(os.devnull, os.O_RDWR)
            for target in (0, 1, 2): os.dup2(fd, target)
            try: _scan_store(root, state, repo)
            except Exception as exc: logging.getLogger(__name__).debug("background scan store failed: %s", type(exc).__name__)
        finally: os._exit(0)
    try: os.waitpid(pid, 0)
    except OSError: pass
    held.close()
    return True


def _newest_rows(root, state, repo, fresh):
    read, now = (_stored_rows if fresh else _cached_rows), time.time()
    got = [g for p in ([state] + ([root / ROWS_FILE] if repo else [])) if (g := read(p, now)) is not None]
    return min(got, key=lambda g: g[1]) if got else None


def _print_cached(root, state, repo, fresh, started=True):
    got = _newest_rows(root, state, repo, fresh)
    if got is None: return False
    rows, age = got
    if repo: rows = [r for r in rows if r.get("repo") == _repo_name(repo)]
    note = ("fresh scan started in background" if started else "fresh scan already running in background") if fresh else "use --fresh to rescan"
    print(f"unlanded: rows from {age:.0f}s ago" + ("; " + note if fresh else " (" + note + ")"), file=sys.stderr)
    render(rows)
    return True


def print_rows(root, fresh=False, repo=None):
    root = pathlib.Path(root)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", _repo_name(repo)) if repo else ""
    state = root / (f"unlanded_rows-{safe}.json" if safe else ROWS_FILE)
    state.parent.mkdir(parents=True, exist_ok=True)
    if fresh:
        started = _scan_in_background(root, state, repo)
        if not _print_cached(root, state, repo, fresh=True, started=started):
            print("unlanded: " + ("fresh scan started in background" if started else "scan already running in background"), file=sys.stderr)
            render([])
        return
    if _print_cached(root, state, repo, fresh=False): return
    with landing_state.try_lock(root / ".unlanded.lock", wait=True):
        got = _newest_rows(root, state, repo, fresh=False)
        if got is not None:
            rows, age = got
            if repo: rows = [r for r in rows if r.get("repo") == _repo_name(repo)]
            print(f"unlanded: rows from {age:.0f}s ago (use --fresh to rescan)", file=sys.stderr)
        else:
            try: rows = _scan_store(root, state, repo)
            except Exception as e:
                print(f"unlanded: {e}", file=sys.stderr)
                raise
        render(rows)
