"""Standing landing pass: landed share, waiting branches, owner briefs and lagging lanes from STATUS, git and telemetry."""
import logging
import collections, contextlib, datetime as dt, functools, os, pathlib, re, shutil
from swarm.core import telemetry as T
from swarm.core.landing import archive, branch as land_branch, proof as lp, ready
from swarm.core.landing.restack import _covers
from swarm.core.paths import ROOT, _fit_core, id_name
from swarm.addons import reports as RPT
from swarm.core import brief as brief_core, config, history, settings
from swarm.core.landing import state as landing_state
LAG_H, STALL_H, MIN_N = 6, 3, 10; OPERATIONAL = landing_state.OPERATIONAL
CHAIN = re.compile(r"(-cont|-retry|-rq\d*)+$"); STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d")
LANDED_POS = re.compile(r"\blanded\b|\bon[\s-]+main\b|\bmerged(?:\s+(?:as|at|in))?\s+[0-9a-f]{7,40}\b", re.I)
LANDED_NEG = re.compile(
    r"(?:\b(?:not|never|cannot|no[\s-]+longer)\b|n['’]t)(?:[\s-]+\w+){0,3}[\s-]+landed\b"
    r"|(?:\b(?:not|never|cannot|no[\s-]+longer)\b|n['’]t)(?:[\s-]+\w+){0,3}[\s-]+merged\b"
    r"|(?:\b(?:not|never|cannot|no[\s-]+longer)\b|n['’]t)(?:[\s-]+\w+){0,2}[\s-]+on[\s-]+main\b"
    r"|\b(?:to|will|should|could|may|might)[\s-]+be[\s-]+merged\b"
    r"|\b(?:un|non)[\s-]?landed\b|tested-not-landed|0\s+of\s+\d+\s+jobs\s+landed", re.I)

def _says_landed(why):
    return bool(LANDED_POS.search(why or "") and not LANDED_NEG.search(why or ""))
stamp = lambda cell: history.epoch(cell[:16])
git = lambda d, *a: landing_state.git_text(d, *a, timeout=120, failure=None)
def ended(root):
    """{job: last end} from telemetry: STATUS rows before 12-21 carry only HH:MMZ."""
    try:
        with contextlib.closing(RPT.connect_ro(T.db_path(root))) as con:
            return {j: stamp(e) for j, e in con.execute("SELECT job, max(ended) FROM jobs WHERE ended IS NOT NULL GROUP BY job")}
    except Exception: return {}
def read_status(root, since):
    """(units, attempts, drops): one unit per job lineage that reported commits; every finished attempt with its lane."""
    units, attempts, drops, last, dated = {}, [], {}, None, ended(root)
    for r in history.rows(history.status_file(root)):
        if len(c := r.cells) < 4: continue
        last = when = next((stamp(x) for x in reversed(c) if STAMP.match(x)), None) or dated.get(c[2]) or last   # rows are appended in order: an undated one is near the last dated one
        lane, job, state = c[1], c[2], c[3]
        if state == "dropped": drops[CHAIN.sub("", job)] = c[4] if len(c) > 4 else ""; continue
        if when is None or when < since or not (state in ("ok", "reviewed", "noop", "no_work") or state.startswith("fail")): continue
        msg = c[4] if len(c) > 4 else ""
        if re.search(r"rc=-(9|15)\b", state + msg): continue   # killed by a restart
        attempts.append((when, lane, state in ("ok", "reviewed", "noop"), next((float(x[:-1]) for x in c[4:] if re.fullmatch(r"\d+(\.\d+)?s", x)), None)))
        if state == "ok" and (m := re.search(r"\bcommits=(\d+)", msg)) and int(m[1]) and not OPERATIONAL.match(job):
            sha = re.search(r"\bsha=([0-9a-f]{6,})", msg); u = units.setdefault(CHAIN.sub("", job), {"at": when, "jobs": [], "lane": lane, "sha": ""})
            u["jobs"].append(job); u["sha"] = sha[1] if sha else u["sha"]
    return units, attempts, drops
@functools.lru_cache(maxsize=4096)
def checkout(d):
    """The repo's main checkout for any worktree/subdirectory of it ('' when d is not in a git worktree)."""
    common = git(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and os.path.realpath(common).endswith(os.sep + ".git"): return os.path.dirname(os.path.realpath(common))
    return (top := git(d, "rev-parse", "--show-toplevel")) and os.path.realpath(top) or ""
def repo_of(root, job):
    """The job's main checkout, from its brief or worktree."""
    for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
        cwd = brief_core.parse_headers(landing_state.brief_text(root, job, dirs=(d,)))[0].get("cwd", "")
        if cwd and os.path.isdir(os.path.expanduser(cwd)) and (got := checkout(os.path.expanduser(cwd))): return got
    return None
main_ref = lambda repo: next((b for b in ("main", "master") if git(repo, "rev-parse", "-q", "--verify", b)), "")
def _visibility(repo, conf):
    return next((k for k in ("public", "safe", "private") if isinstance(repos := conf.get("repos") if isinstance(conf, dict) else {}, dict) and _covers(repos.get(k), repo)), "")
def policy(repo, landing, conf, now):
    """The landing rule that covers repo: a listed one, else local (no remote), pr_only (site.org's own GitHub), or no-rule (someone else's remote)."""
    url, org = git(repo, "remote", "get-url", "origin") or "", config.role("org")
    return ("land_skip" if _covers(landing.get("land_skip"), repo) else "hold" if os.path.realpath(repo) in land_branch._active_holds(landing.get("hold"), now) else "no-merge" if any(str(x).lower() in url.lower() for x in settings.get("landing.no_merge", {"landing": landing})) else "pr_only" if _covers(landing.get("pr_only"), repo) else "auto" if _auto_repo(repo, landing) else _visibility(repo, conf) or ("local" if not url else "pr_only" if org and re.search(r"[:/]" + re.escape(org) + "/", url) else "no-rule"))
PREP, HOST = "landprep", "landhost"   # box-safe rebase and tests; host push/merge/cleanup after it
def active_land(root):
    """Canonical repos with a land brief queued or running now."""
    out = set()
    for p in [p for d in ("queue", "taken") for pat in ("land-*.md", PREP + "-*.md", HOST + "-*.md") for p in (root / d).glob(pat)]:
        try: cwd = brief_core.parse_headers(p.read_text(errors="replace"))[0].get("cwd", "")
        except OSError: continue
        if cwd: cwd = os.path.expanduser(cwd); out.add(os.path.realpath((checkout(cwd) if os.path.isdir(cwd) else "") or cwd))
    return out
def _tip(repo, ref):
    return git(repo, "rev-parse", (lp.lane_ref(repo, ref) if str(ref).startswith("lane/") else "") or ref) or "" if ref else ""
def tested(root, now, conf=None):
    """Tested train rows that wait for an owner PR, grouped by canonical repo, with one count per blocking condition."""
    try: conf = conf if isinstance(conf, dict) else config.load()
    except BaseException: conf = {}
    landing = conf.get("landing") if isinstance(conf.get("landing"), dict) else {}
    rows, counts, unruled = collections.defaultdict(list), collections.Counter(), collections.Counter()
    active, dropped = active_land(pathlib.Path(root)), ready.dropped_branches(root)
    for branch, v in ready.train_branches(root).items():
        if not isinstance(v, dict) or v.get("state") != "tested": continue
        vs = land_branch._tested_verdicts(root, branch, v)
        block = lambda why: (counts.__setitem__(why, counts[why] + 1), True)[1]
        if "drop" in vs and "land" not in vs and block("drop verdict"): continue
        if any(land_branch._review_owner(root, t) for t in land_branch._tested_tids(branch, v)) and block("waits for its owner"): continue
        if not ("land" in vs or any(land_branch._review_none(root, t) or not land_branch._review_header(root, t) for t in land_branch._tested_tids(branch, v))) and block("awaiting review"): continue
        raw = v.get("repo") or ""; repo = checkout(raw) if raw and os.path.isdir(raw) else ""
        if not repo and block("repo missing"): continue
        if (rule := policy(repo, landing, conf, now)) == "auto" and block("train turn"): continue
        if not (main := main_ref(repo)) and block("no main"): continue
        ok = lp.landed_proof(repo, branch, main, status_file=history.status_file(root))[0]
        candidate, train = v.get("candidate") or branch, v.get("train") or ""; tips = {x for x in (v.get("sha"), v.get("src"), _tip(repo, candidate), _tip(repo, branch), _tip(repo, train)) if x}; tid = v.get("job_tid") or v.get("tid") or v.get("review_tid") or lp.lane_name(branch).removeprefix("lane/").removesuffix("-swarm")
        if not tips and block("branch missing"): continue
        if (ok or any(git(repo, "merge-base", "--is-ancestor", tip, main) is not None for tip in tips)) and block("already merged"): continue
        if (branch in dropped or candidate in dropped) and block("dropped"): continue
        import swarm.core.landing.reject as _rej
        _rejwhy = ""
        for _b in (branch, candidate):
            _bad, _why = _rej.rejected(pathlib.Path(root), repo, _b)
            if _bad: _rejwhy = _why; break
        if _rejwhy and block(f"rejected: {_rejwhy}"): continue
        if rule not in ("land_skip", "hold", "no-merge", "no-rule") and v.get("src") and OPERATIONAL.match(CHAIN.sub("", landing_state.resolver_name_tid(tid))) and (git(repo, "diff", "--quiet", f"{main}...{v['src']}") is not None or land_branch._report_only_branch(repo, v["src"], main)) and block("operational report"): continue
        counts[rule if rule in ("land_skip", "hold", "no-merge", "no-rule") else "owner active" if os.path.realpath(repo) in active else "owner needed"] += 1
        if rule == "no-rule": unruled[repo] += 1
        stamp = git(repo, "show", "-s", "--format=%ct", v.get("src") or next(iter(tips)))
        if rule not in ("land_skip", "hold", "no-merge", "no-rule"): rows[repo].append({"at": float(stamp or now), "jobs": [tid], "lane": "train", "sha": (v.get("src") or "")[:12], "key": tid, "state": "waiting", "info": candidate, "train": train, "tested": True, "tip": v.get("src") or "", "branch": branch, "rule": rule})
    return {"rows": dict(rows), "counts": counts, "unruled": unruled}
def names(key, unit):
    """The heads and sha that may name the unit's commit, for one lp.revs read."""
    return [f"refs/heads/lane/{j}-swarm" for j in [key, *reversed(unit["jobs"])]] + [unit["sha"]]
def judge(repo, main, key, unit, why, root=None, refs=None, arch=None):
    """("landed", time) | ("waiting", branch) | ("dropped", why) | ("lost", "") | None for report-only work. refs: lp.revs of names(); arch: lp.archived."""
    root, refs, arch = root or ROOT, lp.revs(repo, names(key, unit)) if refs is None else refs, lp.archived(repo) if arch is None else arch
    heads = names(key, unit)[:-1]; br = next((n.removeprefix("refs/heads/") for n in heads if n in refs), "")
    tip = refs["refs/heads/" + br] if br else refs.get(unit["sha"])
    if not br:   # an archived tip speaks for the unit only when it holds the commit STATUS names: the name may be reused
        old = [(n, *arch[n]) for n in dict.fromkeys(h.removeprefix("refs/heads/") for h in heads) if n in arch]
        got = next(((ref, t) for n, ref, sha in old if (t := lp.archived_proof(root, repo, n, sha, tip or "", main)[0])), None)
        br, tip = got or next(((ref, sha) for _n, ref, sha in old if not tip or lp.holds(repo, sha, tip, main)), ("", tip))
    unit["tip"] = tip
    if (m := re.match(r"landed:\s*([0-9a-f]{7,40})", why or "")) and not (tip and git(repo, "merge-base", "--is-ancestor", tip, main) is not None): unit["tip"] = m[1]   # dropped as landed under another sha: done_gaps checks that one
    if tip and git(repo, "merge-base", "--is-ancestor", tip, main) is not None:
        merge = (git(repo, "rev-list", "--merges", "--ancestry-path", "--reverse", f"{tip}..{main}") or "").split("\n")[0]; return "landed", float(git(repo, "show", "-s", "--format=%ct", merge or tip) or 0)
    if tip and br and (got := lp.landing(root, repo, br, tip, main)[0]): return "landed", float(git(repo, "show", "-s", "--format=%ct", got) or 0)   # landed rebased: the row or ledger says where
    if tip:
        files = (git(repo, "diff", "--name-only", f"{main}...{tip}") or "").split()
        if files and all(land_branch.REPORT_FILE.search(f) for f in files): return None
        if lp.same_tree(repo, main, tip): unit["same_tree"] = True; return "landed", 0.0   # git proof main holds the content; a "landed" drop note is none
    if why is not None:
        if why.startswith("landed"):   # a "merged <sha>" claim counts as landed only when the sha is on this host's target
            if lp.claim_landed(repo, main, why)[0] == "landed": return "landed", 0.0
            return ("unverified", br or tip) if br or tip else ("lost", "")   # the claimed sha alone is nothing to land
        return "dropped", why
    return ("waiting", br) if br else ("lost", "")
def _aliases(xs):
    names = {lp.lane_name(str(x or "")) for x in xs}
    return {x for n in names for x in ((n, n.removeprefix("lane/").removesuffix("-swarm")) if n.startswith("lane/") else (n,)) if x}
def _same_unit(u, x):
    sha, tip = u.get("sha") or "", x.get("tip") or ""
    return bool(_aliases([u.get("info"), u.get("key"), *u.get("jobs", [])]) & _aliases([x.get("branch"), x.get("info"), x.get("train"), x.get("key")])) or len(sha) >= 7 and len(tip) >= 7 and (tip.startswith(sha) or sha.startswith(tip))
def judge_once(repo, main, key, unit, why, root, refs, arch, seen):
    """judge(), asked again only when its answer can change: a landed tip stays landed, a dropped, lost or report-only one waits for main to move. seen: {unit: answer}, updated in place."""
    heads, at = names(key, unit), refs.get("refs/heads/" + main)
    sig = [why, *(refs.get(n) for n in heads), *(arch.get(n.removeprefix("refs/heads/"), ("", ""))[1] for n in heads[:-1])]
    old = seen.get(f"{repo}|{key}") or {}
    if at and old.get("sig") == sig and (old["main"] == at or old["got"] and old["got"][0] == "landed" and not old["same_tree"]):
        unit.update({"tip": old["tip"]}, **({"same_tree": True} if old["same_tree"] else {})); return old["got"] and tuple(old["got"])
    got = judge(repo, main, key, unit, why, root, refs, arch)
    if at and not (got and got[0] in ("waiting", "unverified")): seen[f"{repo}|{key}"] = {"sig": sig, "main": at, "got": got, "tip": unit.get("tip"), "same_tree": unit.get("same_tree", False)}
    else: seen.pop(f"{repo}|{key}", None)
    return got
def collect(root, now, scan=None, seen=None):
    seen = {} if seen is None else seen
    units, attempts, drops = read_status(root, now - (LAG_H + 72) * 3600)
    repos, mains, given_up = {}, {}, ready.dropped_branches(root)
    at = {key: repo for key, u in units.items() if (repo := repo_of(root, u["jobs"][-1]))}
    refs = {repo: lp.revs(repo, ["refs/heads/main", "refs/heads/master"] + [n for key, r in at.items() if r == repo for n in names(key, units[key])]) for repo in set(at.values())}
    arch = {repo: lp.archived(repo) for repo in refs}
    for key, repo in at.items():
        u = units[key]
        if not (main := mains.setdefault(repo, next((b for b in ("main", "master") if "refs/heads/" + b in refs[repo] or git(repo, "rev-parse", "-q", "--verify", b)), None))): continue
        got = judge_once(repo, main, key, u, drops.get(key), root, refs[repo], arch[repo], seen)
        if got and got[0] in ("waiting", "unverified"):   # an unverified claim is itself a dropped.tsv row, so given_up says nothing about it
            if got[0] == "waiting" and lp.lane_name(got[1]) in given_up: got = ("dropped", "dropped.tsv")
            elif "drop" in ready.verdict("rv", key, root).split(","): got = ("dropped", "review said drop")
            elif any(land_branch._review_owner(root, j) for j in (key, *u["jobs"])): continue   # waits for its owner, not a land job's work
            elif got[0] == "waiting":
                import swarm.core.landing.reject as _rej
                _br = got[1] or f"lane/{key}-swarm"
                _bad, _why = _rej.rejected(pathlib.Path(root), repo, _br, main)
                if _bad: continue   # rejected work is never listed for the lander again
        if got: repos.setdefault(repo, []).append({**u, "key": key, "state": got[0], "info": got[1]})
    live = {f"{repo}|{key}" for key, repo in at.items()}
    for k in [k for k in seen if k not in live]: del seen[k]
    scan = tested(root, now) if scan is None else scan
    for repo, items in scan.get("rows", {}).items():
        if not mains.setdefault(repo, main_ref(repo) or None): continue
        units = repos.setdefault(repo, [])
        for x in items:
            if (hit := next((u for u in units if _same_unit(u, x)), None)) is None: units.append(x)
            elif hit.get("state") in ("waiting", "unverified"): hit["tested"] = True; hit["info"] = x.get("info") or hit["info"]; hit.setdefault("train", x.get("train", ""))
    return repos, mains, attempts
def done(root, repos, mains):
    """The done standard over every finished, not dropped unit (landed_proof.done_gaps)."""
    gaps, unreadable = [], 0
    for repo, units in repos.items():
        facts = lp.done_facts(repo, mains[repo], root); units = [u for u in units if u["state"] != "dropped"]
        if facts is None: unreadable += len(units); continue
        gaps += [lp.done_gaps(facts, {u["key"], *u["jobs"]}, u.get("tip"), landed=u.get("same_tree", False)) for u in units]
    return lp.done_line(gaps, unreadable)
def share(units, lo, hi):
    """(landed within LAG_H, finished) for work finished between lo and hi; every unit has had the same time to land."""
    got = [u for u in units if lo <= u["at"] < hi]; return sum(u["state"] == "landed" and u["info"] - u["at"] <= LAG_H * 3600 for u in got), len(got)
pct = lambda x: f"{100 * x[0] / x[1]:.0f}% ({x[0]}/{x[1]})" if x[1] else "-"
_tok = lambda n: RPT.fmt_tokens(int(n or 0), billion_nd=2, thousand_nd=0)
PRI_BASE, PRI_STEP, PRI_CAP = 8, 5, 13
def land_priority(waiting):
    """Priority base 8, +1 per PRI_STEP waiting branches past the first, capped."""
    return min(PRI_CAP, PRI_BASE + max(0, int(waiting or 0) - 1) // PRI_STEP)
def _landed_drops(root):
    """Job ids whose dropped.tsv reason says the branch landed; landed work is no discarded tokens."""
    out = set()
    try: lines = (pathlib.Path(root) / "dropped.tsv").read_text(errors="replace").splitlines()
    except OSError: return out
    for line in lines:
        c = line.split("\t")
        if len(c) > 1 and c[0].strip() not in ("", "-") and _says_landed(c[1]):
            job = c[0].strip().removeprefix("lane/")
            job = job[:-len("-swarm")] if job.endswith("-swarm") else job
            out.add(CHAIN.sub("", job))
    return out
def discarded_tokens(root, repos):
    """{repo basename: tokens} spent on dropped/lost branches, from telemetry; a drop reason that says landed counts as landed."""
    root = pathlib.Path(root); db = T.db_path(root)
    if not db.exists(): return {}
    landed = _landed_drops(root)
    keys = {CHAIN.sub("", u["key"]) for units in repos.values() for u in units if u["state"] in ("dropped", "lost")}
    for r in history.rows(history.status_file(root)):
        jid = CHAIN.sub("", r.job_id)
        why = r.cells[4] if len(r.cells) > 4 else ""
        says = _says_landed(why) or jid in landed
        if r.status == "dropped" and not says: keys.add(jid)
    keys = {k for k in keys if k not in landed}
    if not keys: return {}
    try:
        with contextlib.closing(RPT.connect_ro(db)) as con:
            have = RPT.columns(con, "jobs")
            if not {"job", "repo"} <= have: return {}
            total = T.token_total_sql("jobs") if "tok_in_fresh" in have else "coalesce(tokens_in,0)+coalesce(tokens_out,0)"
            out = collections.defaultdict(int)
            for job, repo, toks in con.execute(f"SELECT job, repo, {total} FROM jobs WHERE job IS NOT NULL AND repo IS NOT NULL"):
                if CHAIN.sub("", job or "") in keys: out[repo] += int(toks or 0)
            return dict(out)
    except Exception: return {}
def rows(repos, mains, now, discarded=None):
    a, b, c = now - (LAG_H + 48) * 3600, now - (LAG_H + 24) * 3600, now - LAG_H * 3600
    out = []
    for repo, units in repos.items():
        wait = sorted((u for u in units if u["state"] in ("waiting", "unverified")), key=lambda u: u["at"])
        last = git(repo, "log", mains[repo], "-1", "--merges", "--grep=lane/", "--format=%ct")
        last = max([float(last or 0), *(u["info"] for u in units if u["state"] == "landed")])
        out.append({"repo": repo, "name": os.path.basename(repo), "now": share(units, b, c), "before": share(units, a, b), "wait": wait, "lost": sum(u["state"] == "lost" for u in units), "since_h": (now - last) / 3600 if last else None, "discarded": (discarded or {}).get(os.path.basename(repo), 0)})
    return sorted(out, key=lambda r: (-len(r["wait"]), r["name"]))
def stalled(r, now):
    """Nothing landed for STALL_H, or the oldest has waited 4x that while newer work landed past it."""
    age = now - r["wait"][0]["at"] if r["wait"] else 0; return age >= 4 * STALL_H * 3600 or age >= STALL_H * 3600 and (r["since_h"] is None or r["since_h"] >= STALL_H)
def brief_prep(r, main):
    """Box-safe half of a landing: rebase and test the named branches, no host tools, no host paths."""
    swarm = config.role("swarm")
    if not swarm: return ""
    listing = "\n".join(f"- {u['info']}" for u in r["wait"][:25])
    return (f"cwd: {r['repo']}\nlane: {settings.effective_lane(settings.get('landing.lane'))}\npri: {land_priority(len(r['wait']))}\nreview: none\nby: {swarm}\n"
            f"Land prep: rebase each branch below onto {main} and test it in this checkout, so a later job can land it. The rebase of the named branches is the whole job: nothing is pushed, nothing is merged into {main}, no PR is opened and no branch is dropped or deleted.\n"
            f"Branches, oldest first:\n{listing}\n"
            f"For each branch: `git checkout -q BRANCH`, then `git rebase {main}`. If a conflict stops it, resolve it keeping both sides' intent, `git add` the files and `git rebase --continue`; a conflict you cannot resolve means `git rebase --abort` and listing the branch as conflicted. Do not rewrite commit messages or trailers.\n"
            "After each rebase run the tests for what changed (the repo's test command from AGENTS.md or CLAUDE.md, else the touched test files), on a box via `boxrun . 'CMD'` from this host, directly when this job is already on a box. A branch whose tests fail stays rebased and is listed as failed.\n"
            "Final message, one line per branch: branch, rebased or conflicted, full tested HEAD SHA, tests pass or fail with the command. Nothing else.\n")
def _hook_paths(repo):
    """Live hook file paths relative to the checkout, safety guard ones only: behaviour files may land like any file."""
    files = land_branch._hook_files(repo)
    listed = settings.get("landing.behaviour_files")
    return sorted(f for f in files if not land_branch._behaviour_hook_file(f, listed))


def brief(r, main, prep=None):
    swarm = config.role("swarm")
    if not swarm: return ""
    org = config.role("org"); behalf = f" on behalf of {org}" if org else ""
    archiving = ": leave that to the swarm, which does it after the landing is proven" if os.path.realpath(r["repo"]) in archive.conf(ROOT)[0] else " (first `git cherry MAIN lane/<job>-swarm` must print no line that starts with +; if it does, leave the\nbranch and list it in your report. Then `git update-ref refs/archive/lane/<job>-swarm\nlane/<job>-swarm`, check that `git rev-parse refs/archive/lane/<job>-swarm` prints the branch's sha, then\n`git update-ref -d refs/heads/lane/<job>-swarm <that sha>`; the commits stay)".replace("MAIN", main)
    listing = "\n".join(f"- {u['info']}" + (f" (tested train {u['train']})" if u.get("train") else "") + f" (finished {(u['at'] and dt.datetime.fromtimestamp(u['at'], dt.timezone.utc)):%m-%d %H:%MZ})" for u in r["wait"][:25])
    pr_rule = "This repo is pr_only: every branch lands through one other-model review and a visible PR merge; never commit it directly to local main.\n" if r.get("rule") == "pr_only" else ""
    leak_rule = "This repo is public: before any push or PR inspect every file added anywhere in the branch's commits, commit by commit and including files later deleted, not only the final diff (walk `git rev-list --reverse MAIN..BRANCH`; for each commit inspect every `git diff-tree --no-commit-id --name-only -r --diff-filter=A COMMIT` path as `git show COMMIT:PATH`); a key, token, secret, private-memory path or personal data means stop and report it, never publish it.\n" if r.get("public") else ""
    remote, barred = settings.get("landing.remote_tests_cmd"), settings.get("landing.no_merge")
    if not remote and shutil.which("boxrun"): remote = ["boxrun", "{dir}", "{cmd}"]   # the swarm's own suites and the lander's tests run on a box by default
    box = " ".join(map(str, remote)).replace("{dir}", "DIR").replace("{cmd}", "'CMD'") + ", ssh box first; " if remote else ""
    hands_off = f"Do not push or open PRs on a repo whose remote URL holds {' or '.join(map(str, barred))}. " if barred else ""
    trigger = "; the merge train has tested owner-PR work ready now" if any(u.get("tested") for u in r["wait"]) else f" and nothing has landed for {STALL_H}h or more"
    hooks = ", ".join(_hook_paths(r["repo"])) or "none"
    return (f"cwd: {r['repo']}\n"
            f"lane: {settings.effective_lane(settings.get('landing.lane'))}\npri: {land_priority(len(r['wait']))}\nwhere: host\nhost_why: merging into this repo's local main, gh push/PR host tools, branch archive refs and the worktree/checkout cleanup all live on this host\nreview: none\nby: {swarm}\n"
            f"You own landing for this repo now; follow its AGENTS.md / CLAUDE.md. {len(r['wait'])} finished branches wait{trigger}. Oldest first:\n{listing}\n{pr_rule}{leak_rule}\n"
            "Branches that change a live hook file are already held off this list for their owner: do not add one back by combining.\n"
            f"Live hook files: {hooks}. Leave changes to safety guard hook files unmerged and report ‘live hook file: owner lands’.\n"
            f"For each branch: check it is still wanted and not already on {main}. Already there: `swarm drop <job> --why landed:<sha>`. Replaced by\nanother branch: `swarm drop <job> --why superseded-by:<job>`. Branches that touch the same files: combine them on one branch first.\n"
            f"Review: a branch needs a review by a model other than the one in its\n"
            f"commit trailer (`swarm status rv-<job>` shows one already done). Without one, queue an rv brief with `swarm add` (`lane: any`, no `model:` line, name the author model in it) and leave that branch;\nif you are a Claude model, never review it yourself. {hands_off}Do not merge a branch under held/,\n"
            f"one marked do-not-land, or one whose review says drop or fix. Do not force-push or reset.\n"
            f"On GitHub a local merge does not count. First look for an open PR for this branch into {main}. Leave the branch if someone else's open PR touches the same files.\n"
            + (f"Prep job {prep} finished. Check each branch with `git merge-base --is-ancestor {main} BRANCH` and compare its full HEAD SHA with the prep result. For an existing PR preserve the reviewed head. For new work rebase if behind {main}. Run the affected tests unless prep explicitly reports a pass and command for this branch at the exact current SHA on current {main}. Leave failing branches unmerged.\n" if prep else
               f"For new work, rebase on current {main}. For an existing PR verify the exact reviewed head against current {main} without rewriting it. In both cases run the tests for what changed on a box when the repo allows it ({box}here only for private repos; a branch marked tested train needs no rerun only when the rebase leaves it on the base the train tested).\n")+
            f"New GitHub PR: push the reviewed branch, use `gh pr create` with the branch name in the title, the test result and a body ending '— Written by <your model> (as swarm lander){behalf}.', report the PR URL and head SHA for the next land pass and end the job immediately. Leave the branch and worktree intact.\n"
            "PR already open at job start: verify the head matches the reviewed and tested commit, then check once with `gh pr checks <n>`. Unless all expected checks are present and every check passes, report the status, leave the PR for the next land pass and end the job. Otherwise merge visibly with `gh pr merge <n> --merge --match-head-commit <sha> --subject \"Merge <branch>\" --body \"Tested: <command> pass\"` and pull; when one PR lands several branches, name every lane branch in that merge subject (`--subject \"Merge lane/a-swarm lane/b-swarm\"`).\n"
            "Local-only repo: merge visibly with `git merge --no-ff -m \"Merge <branch>\"` and include `Tested: <command> pass` in the merge message.\n"
            f"After a verified merge only, update the local checkout (where the repo has an origin: `git -C {r['repo']} merge --ff-only origin/{main}`; never move {main} with `git update-ref` or a fetch refspec), remove the job's worktree (`git worktree remove`, never --force), and have the merged branch archived{archiving}. When the repo has a deployment step, merge every branch you will merge in this job first, then deploy once for the batch and check that result live; never deploy or restart per branch, and use plain `swarm restart` once after the batch (never `--now`, which kills running jobs; the plain restart drains them and coalesces releases).\n"
            "Report in your final message, not in a file or commit: opened PR and head SHA, merged branch and sha per line, dropped with reason, left with what it waits for.\n")
_clean_merge = lambda repo, main, branch: git(repo, "merge-tree", "--write-tree", main, branch) is not None   # merge-tree --write-tree exits 0
_real = lambda xs: {os.path.realpath(os.path.expanduser(str(x))) for x in xs or []}
def _auto_repo(repo, landing):
    real = os.path.realpath(repo)
    return real in _real(landing.get("auto")) or real.startswith(tuple(p + os.sep for p in _real(landing.get("local_auto")))) and not git(real, "remote")
CODE_MERGE_H = 8 * STALL_H   # a clean merge the train has not landed by now gets a model job after all
TRIAGE_HEADER = ("owner", "repo", "branch", "tip", "recommend", "merge_sha", "reason")


def _dropped_reasons(root):
    """{branch: reason} from dropped.tsv, first column exact (the '-' placeholder ignored)."""
    out = {}
    try: lines = (pathlib.Path(root or ROOT) / "dropped.tsv").read_text(errors="replace").splitlines()
    except OSError: return out
    for line in lines:
        c = line.split("\t")
        if c and c[0].strip() not in ("", "-"): out[c[0].strip()] = c[1].strip() if len(c) > 1 else ""
    return out


def _owner_of(repo, owners):
    """Owner session for repo: site.owners maps a session to repo basenames or paths; unmapped repos go to the lander/coordinator."""
    base = os.path.basename(os.path.normpath(str(repo)))
    for owner, xs in (owners or {}).items():
        for x in ([xs] if isinstance(xs, (str, os.PathLike)) else xs or []):
            s = os.path.expanduser(str(x))
            if os.path.basename(s.rstrip("/")) == base or os.path.realpath(s) == os.path.realpath(str(repo)): return owner
    return config.role("coordinator") or "swarm-status"


def _full_sha(repo, sha):
    sha = str(sha or "")
    if not sha: return ""
    return git(repo, "rev-parse", "--verify", "-q", sha + "^{commit}") or ""


def _merge_sha(repo, tip, main_sha):
    """A merge commit on main that holds tip, else tip itself (fast-forward or direct)."""
    got = lp._merge_parent_maps(str(repo), main_sha)
    if got:
        second, later = got
        if sha := second.get(tip) or later.get(tip): return sha
    return tip


def _triage_one(repo, branch, root, owners, dropped, mains):
    out = {"owner": _owner_of(repo, owners), "repo": os.path.basename(os.path.realpath(repo)), "branch": branch,
           "tip": "", "recommend": "drop", "merge_sha": "", "reason": ""}
    tip = git(repo, "rev-parse", "--verify", "-q", "refs/heads/" + branch + "^{commit}")
    if not tip and (ref := lp.lane_ref(repo, branch)): tip = git(repo, "rev-parse", "--verify", "-q", ref + "^{commit}")
    tip = tip or ""
    out["tip"] = tip
    if repo not in mains: mains[repo] = next((b for b in ("main", "master") if git(repo, "rev-parse", "-q", "--verify", b)), "")
    main = mains[repo]
    main_sha = _full_sha(repo, main) if main else ""
    why = dropped.get(branch)
    if why is not None:
        out["reason"] = "dropped.tsv: " + why
        sha = lp.claim(why) or ""
        if not sha and tip and main_sha and git(repo, "merge-base", "--is-ancestor", tip, main_sha) is not None:
            sha = _merge_sha(repo, tip, main_sha)
        out["merge_sha"] = _full_sha(repo, sha) if sha else ""
        return out
    if not tip:
        out["reason"] = "branch not found (stale READY row)"
        return out
    if not main_sha:
        out["recommend"] = "hold"; out["reason"] = "no default branch (main/master)"
        return out
    if git(repo, "merge-base", "--is-ancestor", tip, main_sha) is not None:
        out["merge_sha"] = _merge_sha(repo, tip, main_sha)
        out["reason"] = f"already on {main} at {out['merge_sha']}"
        return out
    if copied := lp.copied(repo, tip, main_sha):
        out["merge_sha"] = _full_sha(repo, copied) or copied
        out["reason"] = f"commits copied on {main} at {out['merge_sha']}"
        return out
    if lp.same_tree(repo, main, tip):
        out["merge_sha"] = main_sha
        out["reason"] = f"same content already on {main} at {main_sha}"
        return out
    out["recommend"] = "land"
    out["reason"] = f"tip {tip[:9]} not on {main}"
    return out


def triage_ready(root=None, branches=None, owners=None, repos=()):
    """Classify READY branches per owner as land or drop, citing the merge sha on the default branch for every drop.
    branches: [(repo_path, branch)]; default reads the landing ready ledger's READY rows and resolves repo basenames from listed_repos/repos."""
    root = pathlib.Path(root or ROOT)
    owners = (config.site("owners") if owners is None else owners) or {}
    if branches is None:
        known = {os.path.basename(str(rp).rstrip("/")): str(rp) for rp in repos}
        try:
            for rp in ready.listed_repos((config.load() or {}).get("landing", {}) or {}, root):
                known.setdefault(os.path.basename(str(rp).rstrip("/")), str(rp))
        except Exception as exc: logging.getLogger(__name__).debug("listed repos read failed: %s", type(exc).__name__)
        branches = []
        for c in landing_state.ready_rows(root):
            if len(c) > 5 and c[5] == "READY":
                br = c[1].strip() if len(c) > 1 and c[1].strip().startswith("lane/") else c[0].strip()
                label = c[7].strip() if len(c) > 7 and c[7].strip() else c[0].strip()
                branches.append((known.get(label, label), br))
    dropped, mains = _dropped_reasons(root), {}
    out = [_triage_one(str(repo), branch, root, owners, dropped, mains) for repo, branch in branches]
    return sorted(out, key=lambda r: (r["owner"], r["repo"], r["branch"]))


def owners(root, table, mains, now, add):
    """One open landing brief per repo. A tested owner-PR backlog triggers it on the next pass; ordinary stalled work keeps the old rate limit."""
    made = []
    try: raw = config.load()
    except BaseException: raw = {}
    landing = raw.get("landing") if isinstance(raw, dict) and isinstance(raw.get("landing"), dict) else {}; active = active_land(root)
    for row in table:
        rule = policy(row["repo"], landing, raw, now); urgent = any(u.get("tested") for u in row["wait"])
        if rule in ("land_skip", "hold", "no-merge", "no-rule") or not urgent and not stalled(row, now): continue
        r = {**row, "rule": rule, "public": _visibility(row["repo"], raw) == "public"}; main = mains[r["repo"]]
        hooks = land_branch._hook_files(r["repo"])
        r["wait"] = [u for u in r["wait"] if not land_branch._live_hook_hold(
            root, r["repo"], u.get("branch") or u["info"], main, u.get("train"), hooks)]
        if not r["wait"]: continue
        if not urgent and rule == "auto":
            if not (need := [u for u in r["wait"] if now - (u["at"] or 0) >= CODE_MERGE_H * 3600 or not _clean_merge(r["repo"], main, u["info"])]): continue
            r = {**r, "wait": need}
        if os.path.realpath(r["repo"]) in active: continue
        name = id_name(r["name"]); name = _fit_core(name, 59) if len(name) > 59 else name; old = list((root / "done").glob(f"{HOST}-{name}-[0-9]*.md")) + list((root / "done").glob(f"land-{name}-[0-9]*.md"))
        if any(now - p.stat().st_mtime < STALL_H * 3600 and (not urgent or all(f"- {u['info']} " in p.read_text(errors="replace") for u in r["wait"])) for p in old): continue   # the same tested list is not handed out twice in STALL_H
        url = git(r["repo"], "remote", "get-url", "origin") or ""
        if "/scratchpad/" in r["repo"] or not urgent and not url and r["since_h"] is None: continue   # a session's throwaway, or a job directory that has no landing at all
        stamp, main = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y%m%d%H%M"), mains[r["repo"]]
        cyc = _cycle(root, name); kind, pid = (cyc[-1][1], cyc[-1][2]) if cyc else ("", "")
        if rule != "pr_only" and kind == PREP and _prep_ok(root, pid) and all(git(r["repo"], "merge-base", "--is-ancestor", main, u["info"]) is not None for u in r["wait"]):
            bid, text = f"{HOST}-{name}-{stamp}", brief(r, main, prep=pid)   # prep rebased and tested them: the host phase verifies, merges and cleans up
        elif kind == PREP or rule == "pr_only":   # prep failed or did not finish, or the PR flow keeps the reviewed head: the whole landing on the host
            bid, text = f"{HOST}-{name}-{stamp}", brief(r, main)
        else: bid, text = f"{PREP}-{name}-{stamp}", brief_prep(r, main)
        if text and add(bid, text): made.append(bid)
    return made
def _stamp_time(p, s):
    """UTC epoch of a 12-digit stamp or a legacy 8-digit one whose year is inferred from the file's mtime."""
    if len(s) == 12: return dt.datetime.strptime(s, "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc).timestamp()
    mtime = p.stat().st_mtime; year = dt.datetime.fromtimestamp(mtime, dt.timezone.utc).year
    for y in (year, year - 1, year + 1):
        t = dt.datetime.strptime(f"{y}{s}", "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc).timestamp()
        if t <= mtime + 86400: return t
    return dt.datetime.strptime(f"{year}{s}", "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc).timestamp()
def _cycle(root, name):
    """This repo's prep and host briefs, oldest first: (stamp, kind, job id) for each one queued, taken or done."""
    out = []
    for kind in (PREP, HOST):
        for d in ("queue", "taken", "done"):
            for p in (root / d).glob(f"{kind}-{name}-*.md"):
                s = p.stem[len(kind) + len(name) + 2:]
                if re.fullmatch(r"(?:\d{12}|\d{8})", s): out.append((_stamp_time(p, s), s, kind, p.stem))
    return [(s, kind, pid) for _, s, kind, pid in sorted(out)]
def _prep_ok(root, pid):
    return (row := history.latest_for_ids(history.status_file(root), [pid]).get(pid)) is not None and row.status == "ok"
def lanes(attempts, repos, now):
    """{lane: why} for lanes behind the fleet over the last day: success 25 points lower, landed share under half, or twice as slow."""
    ok, dur = collections.defaultdict(list), collections.defaultdict(list)
    for when, lane, good, secs in attempts:
        if now - when <= 24 * 3600:
            ok[lane].append(good)
            if secs is not None and good: dur[lane].append(secs)
    units = [u for v in repos.values() for u in v]; lo, hi = now - (LAG_H + 24) * 3600, now - LAG_H * 3600
    fleet_ok, fleet_land = [g for v in ok.values() for g in v], share(units, lo, hi)
    fleet_dur = RPT.median([s for v in dur.values() for s in v]) or 0
    out = {}
    for lane, v in ok.items():
        why = []
        if len(v) >= MIN_N and sum(v) / len(v) < sum(fleet_ok) / len(fleet_ok) - 0.25: why.append(f"success {100 * sum(v) / len(v):.0f}%")
        mine, med = share([u for u in units if u["lane"] == lane], lo, hi), RPT.median(dur[lane])
        if mine[1] >= MIN_N and fleet_land[0] and mine[0] / mine[1] < fleet_land[0] / fleet_land[1] / 2: why.append(f"landed {pct(mine)}, fleet {pct(fleet_land)}")
        if len(dur[lane]) >= MIN_N and fleet_dur and med > 2 * fleet_dur: why.append(f"median {med:.0f}s, fleet {fleet_dur:.0f}s")
        if why: out[lane] = "; ".join(why)
    return out
def report(table, slow, made, now, standard="", scan=None):
    total = lambda k: (sum(r[k][0] for r in table), sum(r[k][1] for r in table))
    lines = [f"# Landing, {dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y-%m-%d %H:%MZ}",
             f"Landed within {LAG_H}h of finishing: {pct(total('now'))}; the 24h before: {pct(total('before'))}. Waiting: {sum(len(r['wait']) for r in table)} branches in {sum(bool(r['wait']) for r in table)} repos." + (standard and f" {standard[0].upper()}{standard[1:]}."), "", "repo | landed in 6h | 24h before | waiting | oldest unlanded | last landing | no branch | discarded tok"]
    for r in table:
        if not (r["wait"] or r["now"][1]): continue
        old = f"{r['wait'][0]['info']} {(now - r['wait'][0]['at']) / 3600:.0f}h" if r["wait"] else "-"
        since = f"{r['since_h']:.0f}h ago" if r["since_h"] is not None else "never"
        lines.append(f"{r['name']} | {pct(r['now'])} | {pct(r['before'])} | {len(r['wait'])} | {old} | {since} | {r['lost']} | {_tok(r.get('discarded'))}")
    if scan:
        counts = scan.get("counts", {}); order = ("owner needed", "owner active", "train turn", "drop verdict", "waits for its owner", "awaiting review", "already merged", "land_skip", "hold", "no-merge", "no-rule", "operational report", "no main", "branch missing", "repo missing", "dropped")
        lines += ["", "Tested owner-PR rows: " + (", ".join(f"{k} {counts[k]}" for k in order if counts.get(k)) or "none")]
        if scan.get("unruled"): lines.append("No landing rule: " + ", ".join(f"{repo} ({n})" for repo, n in sorted(scan["unruled"].items(), key=lambda x: (-x[1], x[0]))))
    lines += ["", "Owners assigned this pass: " + (", ".join(made) or "none"), "Lanes behind: " + ("; ".join(f"{k}: {v}" for k, v in slow.items()) or "none")]
    return "\n".join(lines) + "\n"
def run(root=ROOT, now=None, add=None):
    """(summary line, lanes behind). Without `add` it is a dry pass: it queues and writes nothing."""
    root = pathlib.Path(root); now = dt.datetime.now(dt.timezone.utc).timestamp() if now is None else now
    with lp.ref_pass():
        seen = landing_state.json_read(root / "LAND_JUDGED.json", {})
        scan = tested(root, now); repos, mains, attempts = collect(root, now, scan, seen)
        table = rows(repos, mains, now, discarded_tokens(root, repos)); slow, made = lanes(attempts, repos, now), owners(root, table, mains, now, add) if add else []
        text = report(table, slow, made, now, done(root, repos, mains), scan)
        if add:
            (root / "LAND_SHARE.md").write_text(text); landing_state.json_write(root / "LAND_JUDGED.json", seen)
            with open(root / "LAND_SHARE.tsv", "a") as fh:
                fh.writelines("\t".join(map(str, (int(now), r["name"], *r["now"], *r["before"], len(r["wait"])))) + "\n" for r in table if r["wait"] or r["now"][1])
    return text.split("\n")[1] + f" owners {len(made)}, lanes behind {len(slow)}", slow
if __name__ == "__main__":
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    scan = tested(ROOT, now); repos, mains, attempts = collect(ROOT, now, scan)
    print(report(rows(repos, mains, now, discarded_tokens(ROOT, repos)), lanes(attempts, repos, now), [], now, done(ROOT, repos, mains), scan), end="")
