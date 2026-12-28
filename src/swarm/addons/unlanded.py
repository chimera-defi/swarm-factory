"""The done-but-not-landed count shown by swarm pulse and swarm status, and `swarm unlanded`."""
from __future__ import annotations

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
    root = pathlib.Path(root); base = re.sub(r"(?:-(?:cont|retry\d*|rq|r\d+|t\d+))+$", "", tid or "")
    for bid in dict.fromkeys(x for x in (tid, base) if x):
        for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
            try: text = (root / d / f"{bid}.md").read_text(errors="replace")
            except OSError: continue
            if brief_core.parse_headers(text)[0].get("review", "").strip().lower() == "owner": return True
    return False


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


def _same_subject_and_author_every_commit(repo, main_sha, tip):
    """True when every commit of main..tip has a main commit with the same subject and author time."""
    ids = landing_state.main_identities(repo, main_sha)
    if not ids: return False
    rc, out = landing_state.git_output(repo, "log", "--format=%at %s", f"{main_sha}..{tip}", timeout=60, errors="replace")
    if rc: return False
    mine = [tuple(l.split(" ", 1)) for l in out.splitlines() if " " in l]
    return bool(mine) and all(m in ids for m in mine)


def _checkout(cache, cwd):
    """The git common-dir parent of cwd, i.e. the repo a worktree belongs to."""
    if cwd not in cache:
        rc, out = landing_state.git_output(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=30)[:2]
        cache[cwd] = str(pathlib.Path(out.strip()).parent) if rc == 0 and out.strip() else None
    return cache[cwd]


def _done_unlanded(root, now, last=None, after_h=6, days=3, every_s=3600):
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
    repos, todo, gone, unread = {}, {}, [], 0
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
        if repo := checkout(cwd): todo[job, sha] = [repo]
        else: gone.append((job, sha))
    if gone:
        scratch = os.path.realpath(root) + os.sep   # review clones under the swarm root are not where work lands
        known = {r for d in archive.configured_repos(root) if (r := checkout(d)) and not os.path.realpath(r).startswith(scratch)}
        held = {r: proof.revs(r, [sha for _, sha in gone]) for r in sorted(known)}
        for job, sha in gone:
            if hits := [r for r in held if sha in held[r]]: todo[job, sha] = hits
            else: unread += 1
    rows, read, unowned = [], {}, config.unowned()
    for (job, sha), where in todo.items():
        if not (where := [r for r in where if os.path.basename(r) not in unowned]): continue
        for repo in where:
            if repo not in read: read[repo] = proof.done_facts(repo, config.default_branch(repo), root)
        pairs = [(r, read[r]) for r in where if read[r] is not None]
        if not pairs: unread += 1; continue
        facts = [f for _, f in pairs]
        name = f"lane/{job}-swarm"
        if all(name in f["archived"] and "refs/heads/" + name not in f["heads"] for f in facts): continue
        if any(_train_report_only(root, r, name, f["main"], job) for r, f in pairs): continue
        counted = True
        for r, f in pairs:
            if "merge" not in proof.done_gaps(f, [job], sha): counted = False; break
            if proof.same_tree(r, f["main"], sha) or proof.copied(r, sha, f["main"]): counted = False; break
            if _same_subject_and_author_every_commit(r, f["main"], sha): counted = False; break
        if not counted: seen.add(f"{job} {sha}"); continue
        v = _verdict(root, job)
        rows.append(dict(id=job, repo=os.path.basename(pairs[0][0]), branch=name, age=_age(now, ended.get(job, "")), verdict=v,
                         reason={"fix": "review asks for fix", "land": "verdict land, not merged"}.get(v, "no landed proof")))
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


def _train_report_only(root, repo, branch, main, job):
    """Report-only by the train's own rule, brief included: what the train skips as report-only is not unlanded work."""
    from swarm.core.landing import branch as land_branch
    tid = land_branch._base_tid(job, root)
    brief = landing_state.brief_text(root, tid)
    return land_branch._report_only_branch(repo, branch, main, (), brief)


def _report_only_path(repo, branch, main):
    files = landing_state._changed_files(repo, branch, main)
    return bool(files) and all(_report_path(p) for p in files)


def _ported_to_main(f):
    """The commits a main message records as cherry-picked from (git cherry-pick -x), reverted ones included: a land by hand settles the branch."""
    if "_ported" not in f:
        f["_ported"] = {sha for msg in f.get("message", {}).values() for sha in CHERRY_PICKED.findall(msg or "")}
    return f["_ported"]


def _rv_commits(repo, f, br, build):
    """br's own code commits (not the build's) that main holds neither as they are nor as a copy, by patch, by author time
    and subject on main or on the build lane, or by a main cherry-pick trailer naming them."""
    built = f"refs/heads/{build}" if f"refs/heads/{build}" in f["heads"] else (f["archived"].get(build) or ("",))[0]
    def git(*a): return landing_state.git_output(repo, *a)[:2]
    rc, out = git("log", "--cherry-pick", "--right-only", "--no-merges", "--format=%H%x09%at %s", f"{f['main']}...{br}", *(["^" + built] if built else []))
    if rc: return []
    ids = landing_state.main_identities(repo, f["main"]) or ()
    if built: ids = set(ids) | set(landing_state.main_identities(repo, built) or ())   # a port onto the build lane (same author time and subject)
    ported = _ported_to_main(f)
    own = [l.split("\t", 1)[0] for l in out.splitlines() if "\t" in l and tuple(l.split("\t", 1)[1].split(" ", 1)) not in ids]
    own = [c for c in own if c not in ported and any(not _report_path(p) for p in git("diff-tree", "--no-commit-id", "--name-only", "-r", c)[1].splitlines())]
    rc, ch = git("cherry", f["main"], br)
    proven = {l.split()[1] for l in (ch or "").splitlines() if l.startswith("- ")} if rc == 0 else set()
    return [c for c in own if c not in proven]


def _rv_rows(root, now, read, dropped, checkout, days=3):
    """Reviewer branches an hour to days old whose own code commits main does not have."""
    out, unowned, dropped_branches = [], config.unowned(), sr.dropped_branches(root)
    scratch, repos = os.path.realpath(root) + os.sep, list(read)
    for d in archive.configured_repos(root):
        if (r := checkout(d)) and not os.path.realpath(r).startswith(scratch) and os.path.basename(r) not in unowned and r not in repos:
            repos.append(r)
    for repo in sorted(repos):
        if os.path.basename(repo) in unowned: continue
        cand = []
        for l in landing_state.git_output(repo, "for-each-ref", "--format=%(committerdate:unix) %(refname:short)", "refs/heads/lane/rv*")[1].splitlines():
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
        f = read[repo] if repo in read else (proof.done_facts(repo, "main", root) or proof.done_facts(repo, "master", root))
        if f is None: continue
        for ts, br, tid, job in cand:
            if f.get("main") and _report_only_path(repo, br, f["main"]): continue
            if tid in landed:
                heads = landed[tid] - {""}
                if not heads or landing_state.git_output(repo, "rev-parse", br)[1] in heads: continue
            if not (own := _rv_commits(repo, f, br, f"lane/{job}-swarm")): continue
            out.append(dict(id=tid, repo=os.path.basename(repo), branch=br, age=f"{(now.timestamp() - ts) / 3600:.1f}h", verdict=_verdict(root, job),
                            reason=f"reviewer's own code not on main: {len(own)} commit{'s' * (len(own) > 1)}, last {own[0][:9]}"))
    return out


def unlanded_rows(root, now=None):
    """Rows behind the done-unlanded count, plus reviewer branches with unmerged code commits."""
    now = now or dt.datetime.now(dt.timezone.utc)
    _sum, rows, read, dropped = _done_unlanded(root, now)
    cache = {}
    return sorted([*rows, *_rv_rows(root, now, read, dropped, lambda cwd: _checkout(cache, cwd))], key=lambda r: (r["repo"], r["id"]))


def render(rows):
    print("\t".join(HEADER))
    for r in rows: print("\t".join(str(r[k]) for k in HEADER))


def _cached_rows(path, now):
    d = landing_state.json_read(path, None)
    if not isinstance(d, dict) or not isinstance(d.get("rows"), list) or not all(isinstance(r, dict) for r in d["rows"]): return None
    at = d.get("at")
    if not isinstance(at, (int, float)) or not 0 <= now - at < ROWS_TTL: return None
    return d["rows"], max(0.0, now - at)


def print_rows(root, fresh=False):
    root = pathlib.Path(root)
    state = root / ROWS_FILE
    state.parent.mkdir(parents=True, exist_ok=True)
    with landing_state.try_lock(root / ".unlanded.lock", wait=True):
        got = None if fresh else _cached_rows(state, time.time())
        if got is not None:
            rows, age = got
            print(f"unlanded: rows from {age:.0f}s ago (use --fresh to rescan)", file=sys.stderr)
        else:
            try: rows = unlanded_rows(root)
            except Exception as e:
                print(f"unlanded: {e}", file=sys.stderr)
                raise
            landing_state.json_write(state, {"at": time.time(), "rows": rows})
        render(rows)
