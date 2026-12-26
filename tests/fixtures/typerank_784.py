#!/usr/bin/env python3
"""ASKS 784 part 2: 72h landed/used rate by brief type, family and lane; rank queued briefs.

Read-only. Run:
  uv run --no-project python typerank_784.py [--end 2026-12-26T06:12Z] [--root SWARM_ROOT] [--queue-only]
Sources (swarm root): STATUS.tsv (finished events = attempts), telemetry.db (jobs: brief_type,
duration, tokens, by job name), train.json + landed.txt (merged branches = landed), queue/*.md (queued).
Landed = branch lane/<job>-swarm merged (train.json state merged or landed.txt), any time.
Used (review/scan/plan, not landing): review (rv-, rv2-) = its target job's branch merged, or the review log
says drop and the target did not merge; scan/plan = state ok and
detail not no-change/no_work/noop (proxy: no report-consumption record exists).
Conflict resolvers (res-/resb-/rb-/rbb-) are always type build. A row holding several types is "mixed".
Family = the land_rate_1222 kind() (rv2- kept apart from rv-); owner/other is split by the first hyphen token.
"""
import argparse, bisect, collections, datetime as dt, json, pathlib, re, sqlite3, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from land_rate_1222 import brief_text, is_report, report_used
from swarm.core.landing.review import parse_verdict  # src is on sys.path via land_rate_1222

p = argparse.ArgumentParser()
p.add_argument("--end", default=None)
p.add_argument("--root", default=".")
p.add_argument("--hours", type=int, default=72)
p.add_argument("--queue", default=None, help="file from `ls queue > FILE` (pins the queue for a reproducible run)")
a = p.parse_args()
ROOT = pathlib.Path(a.root)
END = dt.datetime.strptime(a.end, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc) if a.end else dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
START = END - dt.timedelta(hours=a.hours)
FIN = re.compile(r"(ok|fail|reviewed|noop|quota)")


def ep(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)


def status_events():
    raw = [l.split("\t") for l in (ROOT / "STATUS.tsv").read_text().splitlines()]
    rows = []
    for r in raw:
        if len(r) < 4:
            continue
        full = next((c for c in (r[0], r[-1]) if re.fullmatch(r"20\d\d-\d\d-\d\dT\d\d:\d\dZ", c)), None)
        rows.append((r, ep(full) if full else None))
    known = [(i, t) for i, (_, t) in enumerate(rows) if t is not None]
    ki = [i for i, _ in known]
    tol = dt.timedelta(minutes=30)
    out = []
    for i, (r, t) in enumerate(rows):
        if t is None:
            if not re.fullmatch(r"\d\d:\d\dZ", r[0]):
                continue
            hh, mm = int(r[0][:2]), int(r[0][3:5])
            pos = bisect.bisect_left(ki, i)
            prev_t = known[pos - 1][1] if pos > 0 else None
            next_t = known[pos][1] if pos < len(known) else None
            if prev_t and next_t:
                cands = set()
                for anchor in (prev_t, next_t):
                    base = anchor.replace(hour=hh, minute=mm, second=0)
                    for d in range(-3, 4):
                        c = base + dt.timedelta(days=d)
                        if prev_t - tol <= c <= next_t + tol:
                            cands.add(c)
                if not cands:
                    continue
                dist = lambda c: min(abs((c - prev_t).total_seconds()), abs((c - next_t).total_seconds()))
                best = min(dist(c) for c in cands)
                near = [c for c in cands if dist(c) == best]
                if len(near) > 1:
                    print(f"warning: ambiguous HH:MM row {r[0]} {r[2]} skipped", file=sys.stderr)
                    continue
                t = near[0]
            elif next_t:
                t = next_t.replace(hour=hh, minute=mm, second=0)
                while t > next_t + tol:
                    t -= dt.timedelta(days=1)
            elif prev_t:
                t = prev_t.replace(hour=hh, minute=mm, second=0)
                if t < prev_t - tol:
                    t += dt.timedelta(days=1)
            else:
                continue
        out.append((t, r[1], r[2], r[3], r[4] if len(r) > 4 else ""))
    return out[::-1]


def kind(t):
    if re.match(r"(ul)?rv2?-", t): return "review"
    for k in ("hunt", "slim", "gaps", "audit", "sec", "perf", "edge", "docs", "lint", "cover", "res", "rb"):
        if t.startswith(k + "-"): return k
    if "-pass-" in t or t.startswith("pass-"): return "per-repo pass"
    if t.startswith("ul-"): return "ul (backlog split)"
    if t.startswith("merged-sw"): return "groom-merged"
    return "owner/other"


def family(t):
    if re.match(r"(ul)?rv2-", t): return "rv2"
    k = kind(t)
    return t.split("-")[0] if k == "owner/other" else k


def target(t):
    return re.sub(r"^(ul)?rv2?-", "", t)


tr = json.load(open(ROOT / "train.json"))["branches"]
MERGED = set(b for b, v in tr.items() if v.get("state") == "merged") | set(l.strip() for l in open(ROOT / "landed.txt") if l.strip())


def merged(t):
    return any(("lane/%s%s-swarm" % (t, s)) in MERGED for s in ("", "-cont"))


def says_drop(job, lane):
    p = ROOT / "out" / f"{job}.{lane}.log"
    return p.is_file() and parse_verdict(p.read_text(errors="replace")) == "drop"


def land_targets(job):
    text = brief_text(ROOT, job)
    return [n for n in re.findall(r"(?:refs/archive/lane/|lane/)([^\s/]+?)(?:-train)?-swarm\b", text)]


con = sqlite3.connect(f"file:{ROOT / 'telemetry.db'}?mode=ro", uri=True)
TEL = collections.defaultdict(lambda: [0.0, 0])  # job -> [dur_s, tokens] across window attempts
TYPE = {}
for job, bt, dur, ti, to in con.execute(
    "SELECT job, brief_type, dur_s, tokens_in, tokens_out FROM jobs WHERE ended >= ? AND ended < ?",
    (START.strftime("%Y-%m-%dT%H:%MZ"), END.strftime("%Y-%m-%dT%H:%MZ"))):
    TEL[job][0] += dur or 0
    TEL[job][1] += (ti or 0) + (to or 0)
    TYPE.setdefault(job, bt)
tel_n = con.execute("SELECT COUNT(*) FROM jobs WHERE ended >= ? AND ended < ?",
                    (START.strftime("%Y-%m-%dT%H:%MZ"), END.strftime("%Y-%m-%dT%H:%MZ"))).fetchone()[0]

# attempts = finished STATUS events in window
ATT = []
for t, lane, job, st, det in status_events():
    if not (START <= t < END) or not FIN.match(st):
        continue
    bt = TYPE.get(job) or ("review" if kind(job) == "review" else "build")
    if kind(job) == "review":
        bt = "review"
    if bt == "work" or job.startswith(("res-", "resb-", "rb-", "rbb-")):
        bt = "build"
    if job.startswith("land-"):
        bt = "land"
        used = any(merged(t) for t in land_targets(job))
    elif kind(job) == "review":
        used = st.startswith("reviewed") and (merged(target(job)) or says_drop(job, lane))
    elif is_report(ROOT, job) or "no branch, applied live" in det:
        bt = "report"
        used = report_used(ROOT, job, st, det)
    else:
        used = st.startswith("ok") and not re.match(r"(no-change|no_work|noop)", det)
    landed = merged(job) if bt == "build" else False
    ok = (landed if bt == "build" else used)
    ATT.append(dict(lane=lane, job=job, st=st, bt=bt, fam=family(job), ok=ok, landed=merged(job)))

JOB = collections.OrderedDict()
for r in ATT:
    j = JOB.setdefault(r["job"], dict(r, attempts=0))
    j["attempts"] += 1
    j["ok"] = j["ok"] or r["ok"]
    j["lane"] = r["lane"]
JOBS = list(JOB.values())
print(f"# window {START:%Y-%m-%dT%H:%MZ} .. {END:%Y-%m-%dT%H:%MZ}")
print(f"# STATUS finished events (attempts): {len(ATT)}; distinct jobs: {len(JOBS)}; telemetry attempts in window: {tel_n}")

def table(title, key, rows):
    print(f"\n== {title}")
    print("key\ttype\tn\tlanded_or_used\trate%\tmin/landed\ttok/landed")
    agg = collections.defaultdict(lambda: [0, 0, 0.0, 0, collections.Counter()])
    seen = {}
    for r in rows:
        k = key(r)
        g = agg[k]
        g[0] += 1
        g[1] += int(r["ok"])
        g[4][r["bt"]] += 1
        seen.setdefault(r["job"], k)
    for j, k in seen.items():
        agg[k][2] += TEL[j][0] / 60
        agg[k][3] += TEL[j][1]
    out = []
    for k, (n, ok, mins, toks, bts) in agg.items():
        out.append((100 * ok / n, k, next(iter(bts)) if len(bts) == 1 else "mixed", n, ok, mins / ok if ok else float("nan"), toks / ok if ok else float("nan")))
    for rate, k, bt, n, ok, mpl, tpl in sorted(out, key=lambda x: (x[0], -x[3])):
        print(f"{k}\t{bt}\t{n}\t{ok}\t{rate:.1f}\t{mpl:.1f}\t{tpl:,.0f}")
    return {k: (g[0], g[1]) for k, g in agg.items()}


table("by brief type (distinct jobs)", lambda r: r["bt"], JOBS)
FAM = table("by family (distinct jobs)", lambda r: r["fam"], JOBS)
table("by lane (distinct jobs, lane of last attempt)", lambda r: r["lane"], JOBS)
famrate = FAM
FAMTYPE = {}
for r in JOBS:
    FAMTYPE.setdefault(r["fam"], collections.Counter())[r["bt"]] += 1

if a.queue:
    Q = [l.strip() for l in open(a.queue) if l.strip()]
else:
    Q = sorted(x.name for x in (ROOT / "queue").iterdir() if not x.name.startswith("."))
print(f"\n== queued briefs: {len(Q)} (ls queue | wc -l equivalent, from {a.queue or 'live listing'})")
print("rank\tbrief\tfamily\tfam_n\tfam_ok\tfam_rate%\tverdict")
rows = []
for name in Q:
    t = re.sub(r"\.md$", "", name)
    fam = family(t)
    n, ok = famrate.get(fam, [0, 0])
    rate = 100 * ok / n if n else -1.0
    fbts = FAMTYPE.get(fam) or collections.Counter()
    fbt = fbts.most_common(1)[0][0] if fbts else ("report" if is_report(ROOT, t) else "build")
    if n < 10:
        v = "n<10"
    elif rate >= 15:
        v = "keep"
    elif fbt == "report":
        v = "keep (report; do not stop)"
    elif fbt == "land":
        v = "keep (land)"
    elif fbt == "review" and fam == "rv2":
        v = "stop-or-fix (sensitive diffs only)"
    else:
        v = "stop-or-fix"
    rows.append((rate, t, fam, n, ok, rate, v))
rows.sort(key=lambda x: (-x[0], x[1]))
for i, (_, t, fam, n, ok, rate, v) in enumerate(rows, 1):
    print(f"{i}\t{t}\t{fam}\t{n}\t{ok}\t{'-' if n == 0 else f'{rate:.1f}'}\t{v}")

print("\n== families n>=10 under 15%: top fail causes (telemetry attempts in window)")
FC = collections.defaultdict(collections.Counter)
for job, fail in con.execute("SELECT job, fail_cause FROM jobs WHERE ended >= ? AND ended < ? AND ok = 0",
                             (START.strftime("%Y-%m-%dT%H:%MZ"), END.strftime("%Y-%m-%dT%H:%MZ"))):
    FC[family(job)][(fail or "none")[:40]] += 1
for fam, (n, ok) in sorted(famrate.items(), key=lambda x: x[1][1] / x[1][0]):
    if n >= 10 and 100 * ok / n < 15:
        print(f"{fam}\tn={n}\tlanded_or_used={ok}\t" + "; ".join(f"{c} x{k}" for c, k in FC[fam].most_common(2)))
