"""The per-day readback under the weekly pulse line: seven UTC days, one line each, plus the plain-words line."""
from __future__ import annotations
import datetime as dt
import re
import sqlite3
import subprocess



UTC = dt.timezone.utc
TEST_PATH = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*$")


def _git(root, *args):
    """Keep trailing whitespace and distinguish failure from empty output."""
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(root, *args, text=True, timeout=60, unavailable=subprocess.CompletedProcess(args, 124, "", "git unavailable"))
    return r.stdout if r.returncode == 0 else None


def _default_branch(root):
    """The repo's default-branch tip with the landing system's local/remote resolution, batched into few git reads."""
    text = _git(root, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref:short)",
                "refs/heads", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master")
    refs = {}
    for ln in (text or "").splitlines():
        p = ln.split("\0")
        if len(p) == 3: refs[p[0]] = (p[1], p[2])
    origin_head = refs.get("refs/remotes/origin/HEAD", ("", ""))
    ref = origin_head[1]
    if not ref:
        for b in ("main", "master"):
            if "refs/remotes/origin/" + b in refs: ref = "origin/" + b; break
    name = ref.removeprefix("origin/") if ref else ""
    local = next((b for b in (name, "main", "master") if b and "refs/heads/" + b in refs), "")
    if ref and local:
        remote = refs.get("refs/remotes/" + ref, (origin_head[0], ""))[0]
        if refs["refs/heads/" + local][0] != remote and _git(root, "merge-base", "--is-ancestor", local, ref) is not None:
            return ref
    if local or ref: return local or ref
    head = (_git(root, "symbolic-ref", "--short", "-q", "HEAD") or "").strip()
    return head or "HEAD"


def _merged_lines(root, now, days, branch=None, count_only=False):
    """{UTC day: [commits, net non-test lines, net test lines]} for commits on the default branch of the swarm's own repo; None when git cannot read it. count_only leaves both line counts 0 and skips the numstat diff."""
    since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT00:00Z")
    branch = branch or _default_branch(root)
    stat = [] if count_only else ["--numstat"]
    out = _git(root, "log", "--no-merges", *stat, "--format=\x01%ct", f"--since={since}", branch, "--")
    if out is None: return None
    per = {}
    for block in out.split("\x01")[1:]:
        lines = block.splitlines()
        if not lines: continue
        day = dt.datetime.fromtimestamp(int(lines[0].strip()), UTC).strftime("%Y-%m-%d")
        c = per.setdefault(day, [0, 0, 0]); c[0] += 1
        for ln in lines[1:]:
            p = ln.split("\t")
            if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
                c[2 if TEST_PATH.search(p[2]) else 1] += int(p[0]) - int(p[1])
    return per


def _landed_by_day(con, root, now, days):
    """{day: (own repo landed, other repos landed)} from lands rows that count as landed (outcome NULL); None when the store cannot say."""
    try:
        own = (_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir") or "").strip()
        since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT00:00Z")
        out = {}
        for ts, repo in con.execute("SELECT substr(ts,1,10), repo FROM lands WHERE outcome IS NULL AND ts>=?", (since,)).fetchall():
            o, x = out.get(ts, (0, 0)); out[ts] = (o + (repo == own), x + (repo != own))
        return out
    except sqlite3.Error: return None


def _jobs_by_day(con, now, days):
    """{day: (build briefs run, fresh tokens of jobs ended that day)}; None when the store lacks the columns."""
    try:
        since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT00:00Z")
        return {d: (b, t) for d, b, t in con.execute("SELECT substr(ended,1,10), sum(brief_type='build'), sum(coalesce(tok_in_fresh,0)+coalesce(tok_output,0)) FROM jobs WHERE ended>=? GROUP BY 1", (since,)).fetchall()}
    except sqlite3.Error: return None


def daily_rows(con, root, now, days=7):
    """One dict per UTC day, oldest first: commits and net code/test lines merged here, builds run, share landed, landed own vs other, tokens per landed job, and the figures that are missing."""
    merged, landed, jobs = _merged_lines(root, now, days), _landed_by_day(con, root, now, days), _jobs_by_day(con, now, days)
    out = []
    for i in range(days - 1, -1, -1):
        day = (now - dt.timedelta(days=i)).strftime("%Y-%m-%d")
        m = merged.get(day, [0, 0, 0]) if merged is not None else None
        lo, lx = landed.get(day, (0, 0)) if landed is not None else (None, None)
        b, tok = jobs.get(day, (0, 0)) if jobs is not None else (None, None)
        n = None if lo is None else lo + lx
        share = None if b in (None, 0) or n is None else n / b
        tpl = None if tok is None or not n else tok / n
        miss = [k for k, v in (("git", merged), ("lands", landed), ("jobs", jobs)) if v is None]
        out.append(dict(day=day, part=(day == now.strftime("%Y-%m-%d")), commits=m and m[0], code=m and m[1], test=m and m[2], builds=b, landed=n, own=lo, other=lx, share=share, tok_per_land=tpl, missing=miss))
    return out


def _day_line(d):
    f = lambda v, fmt="{}": "-" if v is None else fmt.format(v)
    k = lambda v: "-" if v is None else f"{v / 1000:.0f}k"
    share = "-" if d["share"] is None else f"{100 * d['share']:.0f}% ({d['landed']}/{d['builds']})"
    miss = f" | MISSING {', '.join(d['missing'])}: no data for this figure" if d["missing"] else ""
    return (f"-- day {d['day']}{' (part day)' if d.get('part') else ''} -- commits {f(d['commits'])} net code {f(d['code'], '{:+d}')} test {f(d['test'], '{:+d}')} lines | builds run {f(d['builds'])} | "
            f"share landed {share} | landed own repo {f(d['own'])} vs other {f(d['other'])} | tok per landed {k(d['tok_per_land'])}{miss}")


def _rising_line(days):
    """Plain words when code and commits rose over the last 3 complete days against the 3 before and own-repo landed jobs did not. Information only."""
    complete = days[:-1]
    if len(complete) < 6: return None
    last, prev = complete[-3:], complete[-6:-3]
    if any(d[k] is None for d in complete for k in ("commits", "code", "own")): return None
    s = lambda rows, k: sum(r.get(k) or 0 for r in rows)
    if not (s(last, "commits") > s(prev, "commits") and s(last, "code") > s(prev, "code")) or s(last, "own") > s(prev, "own"): return None
    return (f"-- plain words -- code and commits rose over the last 3 complete days (commits {s(prev, 'commits')}->{s(last, 'commits')}, net code lines {s(prev, 'code'):+d}->{s(last, 'code'):+d}), "
            f"but own-repo landed jobs did not ({s(prev, 'own')}->{s(last, 'own')}); landed in other repos {s(prev, 'other')}->{s(last, 'other')}. Information only: nothing is held, refused or queued.")


def daily_lines(days):
    """One line per day, then the plain-words line when it applies."""
    out = [_day_line(d) for d in days]
    if days and (r := _rising_line(days)): out.append(r)
    return out
