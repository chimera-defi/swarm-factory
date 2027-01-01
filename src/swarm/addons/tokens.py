"""Token and quota reports: swarm tokens (spend by lane, model, session and owner) and opencode tokens/s into SPEED.tsv. Read-only on every source."""
from __future__ import annotations
import logging

import argparse
import collections
import contextlib
import datetime as dt
import json
import pathlib
import re
import sys
import time

from .reports import PULSE, _merge, columns, dict_rows, fmt_tokens, iso_minute, job_token_parts, md_row, md_table, median, num, percentile, row, rows, tsv
from swarm.core import config, telemetry
from swarm.core.telemetry_parse import MIN_GEN_S, messages

TOKEN_NO_OWNER = "swarm, no owner recorded"


def token_db(root, tele):
    """The telemetry store path for a report root, via the injected telemetry module."""
    return pathlib.Path(tele.db_path(root))


def day_of(ts):
    return (ts or "")[:10]


def fmt_usd(x):
    return f"${x:,.2f}" if abs(x) >= 0.01 or x == 0 else f"${x:.4f}"


def fmt_tok(x):
    return fmt_tokens(x or 0, thousand_nd=0)


def token_windows(today, days):
    t = dt.date.fromisoformat(today)
    cur = [(t - dt.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    prev = [(t - dt.timedelta(days=i)).isoformat() for i in range(2 * days - 1, days - 1, -1)]
    return set(cur), set(prev), cur[0], cur[-1], prev[0], prev[-1]


def token_load_jobs(con, days):
    """Normalized job rows for the given days. Works with schema 2 (provider_key/model_key/tok_*)
    and with the older provider/model/tokens_* columns."""
    have = columns(con, "jobs")
    if not have: return []
    sub = {}
    if "brief_id" in have:
        for brief, who in rows(con, "SELECT brief_id, submitter FROM job_submitters", default=[]):
            if brief: sub.setdefault(brief, who)
    out = []
    for r in dict_rows(con, "SELECT * FROM jobs WHERE ended IS NOT NULL", default=[]):
        day = day_of(r.get("ended"))
        if day not in days: continue
        model = r.get("model_key") or r.get("model_res") or r.get("model") or "unknown"
        owner = sub.get(r.get("brief_id") or ""); name = r.get("job") or r.get("id") or ""
        if not owner or owner == name.split("-")[0]: owner = TOKEN_NO_OWNER
        tin, tout, cr, _ = job_token_parts(r); ok = r.get("success") if r.get("success") is not None else r.get("ok")
        out.append(dict(day=day, lane=r.get("lane") or "unknown", model=model, provider=r.get("provider_key") or r.get("provider") or "unknown",
                        plan=r.get("plan_name") or r.get("billing") or "", route=r.get("route") or "", effort=r.get("effort") or "default", owner=owner,
                        session=r.get("id") or "", sessions=r.get("session_ids") or "", tin=num(tin), tout=num(tout), cr=num(cr),
                        cw=num(r.get("tok_cache_write")), cost=num(r.get("cost_usd")), success=num(ok), attempt=num(r.get("attempt_no")) or 1,
                        cause=r.get("fail_cause") or "", brief=r.get("brief_id") or "", job=r.get("job") or "", schema2="provider_key" in r or "model_key" in r))
    return out


def token_load_claude(con, days, age_days, use_transcripts=True, projects=None, stream=None):
    """Claude spend. Transcript records (deduped by message id, same rates as the telemetry ingest)
    cover both windows; the claude_usage table is the cross-check."""
    rs = []
    if use_transcripts and stream is not None:
        try: rs = stream(days, age_days, projects=projects)
        except Exception as e: print(f"token_report: transcript scan skipped ({e})", file=sys.stderr)
    table = {}
    if columns(con, "claude_usage"):
        for day, model, n, tin, tout, cr, cw, cost in rows(con, "SELECT day, model, messages, tokens_in, tokens_out, cache_read, cache_write, cost_usd FROM claude_usage", default=[]):
            table[(day, model)] = (num(tin), num(tout), num(cr), num(cw), num(cost), num(n))
    used_table = not rs and bool(table)
    if used_table:
        for (day, model), (tin, tout, cr, cw, cost, n) in table.items():
            if day in days: rs.append(dict(day=day, model=model, project="(claude_usage table)", session="", cwd="", tin=tin, tout=tout, cr=cr, cw=cw, cost=cost))
    return rs, table, used_table


def owner_of(project):
    p = (project or "unknown").lstrip("-")
    for pre in config.site("project_prefixes"):   # first match wins: longest first
        if p.startswith(pre): return p[len(pre):] or p
    if p.startswith("tmp"): return "tmp"
    return p or "unknown"


def bucket(rs, keys):
    out = collections.defaultdict(lambda: dict(tin=0.0, tout=0.0, cr=0.0, cw=0.0, cost=0.0, n=0))
    for r in rs:
        b = out[tuple(r.get(x) or "unknown" for x in keys) if len(keys) > 1 else (r.get(keys[0]) or "unknown",)]
        for f in ("tin", "tout", "cr", "cw", "cost"): b[f] += r.get(f) or 0
        b["n"] += r.get("n", 1)
    return out


def tok_excl_cache(b): return b["tin"] + b["tout"] + b["cw"]


def split(rs, cur, prev): return [r for r in rs if r["day"] in cur], [r for r in rs if r["day"] in prev]


def spend_table(cur, prev, labels):
    toks = lambda b: tok_excl_cache(b) if b else 0.0
    keys = sorted(set(cur) | set(prev), key=lambda k: (-(cur.get(k, {}).get("cost", 0) + prev.get(k, {}).get("cost", 0)),
                                                       -(toks(cur.get(k)) + toks(prev.get(k)))))
    rows = []
    for k in keys[:12]:
        c, p = cur.get(k), prev.get(k); cc, pc, ct, pt = (c or {}).get("cost", 0), (p or {}).get("cost", 0), toks(c), toks(p)
        if cc or pc or ct or pt:
            rows.append(md_row([*k, fmt_usd(cc), fmt_usd(pc), "new" if not pc else f"{(cc - pc) / pc * 100:+.0f}%", fmt_tok(ct)]))
    return md_table(labels + ["7 d cost", "prior 7 d", "change", "tokens (excl cache)"], rows)


def token_quota_section(con, meter_files=(), weekly_limit=None, provider_costs=None):
    lines, pressure, meters = [], [], {}
    for f in meter_files:
        try: d = json.loads(f.read_text())
        except (OSError, ValueError): continue
        if isinstance(d, dict): meters.update(d)
    if meters:
        lines.append("Meters (last read):")
        for lane in sorted(meters):
            m = meters[lane] if isinstance(meters[lane], dict) else {}
            win = m.get("windows") if isinstance(m.get("windows"), dict) else {}
            pcts = [(w, num(v.get("used_pct"))) for w, v in win.items() if isinstance(v, dict) and v.get("used_pct") is not None]
            bits = [f"{w} {pct:.0f}%" for w, pct in pcts]
            if not bits and m.get("used_pct") is not None:
                pct = num(m.get("used_pct")); bits = [f"{pct:.0f}%"]
                if pct >= 90: pressure.append(f"{lane} {pct:.0f}%")
            if bits:
                lines.append(f"- {lane}: " + ", ".join(bits))
                pressure += [f"{lane} {w} {pct:.0f}%" for w, pct in pcts if pct >= 90]
    if columns(con, "meter"):
        latest = {(l, w): (t, f) for t, l, w, f in rows(con, "SELECT ts, lane, window, used_frac FROM meter ORDER BY ts", default=[])}; near = []
        for (l, w), (t, f) in sorted(((k, v) for k, v in latest.items() if v[1] is not None), key=lambda kv: -kv[1][1]):
            if f >= 0.90 and t >= (dt.date.today() - dt.timedelta(days=3)).isoformat():
                near.append(f"- {l} {w}: {f * 100:.0f}% used ({t})"); pressure.append(f"{l} {w} {f * 100:.0f}%")
        if near: lines += ["", "Lane meters at or near a limit (>=90%, last 3 d):", *near]
    if weekly_limit is not None:
        try:
            if len(rs := weekly_limit.read_text().strip().splitlines()) > 1:
                z = rs[-1].split(","); lines += ["", f"Claude weekly limit: {z[2]}% used at {z[0]} (resets {z[1]})"]
        except OSError: pass
    if provider_costs is not None and provider_costs.exists():
        latest = {}
        for line in provider_costs.read_text(errors="replace").splitlines():
            p = line.split("\t")
            if len(p) >= 4 and (p[2].endswith("used_pct") or p[2] in ("spend_7d_usd", "spend_today_usd", "balance_usd")): latest[(p[1], p[2])] = (p[0], p[3])
        if latest:
            lines += ["", "Provider accounting (latest):"]
            for (pr, m), (t, v) in sorted(latest.items()):
                sh = f"{num(v):.0f}%" if m.endswith("used_pct") else fmt_usd(num(v)); lines.append(f"- {pr} {m}: {sh} ({t[:16]})")
                if m.endswith("used_pct") and num(v) >= 90: pressure.append(f"{pr} {m} {num(v):.0f}%")
    return lines, sorted(set(pressure))


def token_collect(today, days=7, db=None, transcripts=True, projects=None, meter_files=(), weekly_limit=None, provider_costs=None, tele=None):
    cur, prev, c0, c1, p0, p1 = token_windows(today, days)
    with contextlib.closing(tele.open_ro(path=db)) as con:
        jobs = token_load_jobs(con, cur | prev); claude, table, tu = token_load_claude(con, cur | prev, days * 2 + 1, transcripts, projects, tele.claude_stream_totals)
        quota, pressure = token_quota_section(con, meter_files, weekly_limit, provider_costs)
        cov = {"jobs": row(con, "SELECT min(ended), max(ended), count(*) FROM jobs", default=None) or (None, None, 0),
               "claude": row(con, "SELECT min(day), max(day), count(*) FROM claude_usage", default=None) or (None, None, 0)}
    for j in jobs: j["src"] = "swarm"
    for c in claude:
        c["owner"] = owner_of(c["project"]); c["lane"] = "claude-" + re.sub(r"[^a-z0-9]+", "-", c["model"].replace("claude-", "")).strip("-"); c["src"] = "claude"
    return dict(jobs=jobs, claude=claude, table=table, table_used=tu, quota=quota, pressure=pressure, coverage=cov, cur=(c0, c1), prev=(p0, p1), today=today, days=days)


def token_render(d, db_name, change_date=None):
    today = d["today"]
    cur_days, prev_days, c0, c1, p0, p1 = token_windows(today, d["days"]); change_date = change_date or c0
    cJ, pJ = split(d["jobs"], cur_days, prev_days)
    cC, pC = split(d["claude"], cur_days, prev_days)

    def totals(rows_):
        return dict(cost=sum(r["cost"] for r in rows_), tok=sum(r["tin"] + r["tout"] + r["cw"] for r in rows_))

    jc, jp, cc, cp = totals(cJ), totals(pJ), totals(cC), totals(pC)
    tc = jc["cost"] + cc["cost"]

    def change(new, old):
        return f"{(new - old) / old * 100:+.0f}%" if old else "no earlier data"

    L = [f"# Token report — {today}, {c0} to {c1} vs {p0} to {p1}", "",
         f"**Result:** Claude sessions used {fmt_usd(cc['cost'])} in 7 days, {change(cc['cost'], cp['cost'])} "
         f"on the prior 7 days ({fmt_usd(cp['cost'])}). The swarm added {fmt_usd(jc['cost'])}"
         + (f", {change(jc['cost'], jp['cost'])}." if jp["cost"] else " (no earlier swarm cost to compare)."), "",
         "- Claude dollars are the list price of the tokens, not money paid. Swarm dollars are as recorded; flat plans show $0."]; ap = L.append
    if not jp["cost"] and d["coverage"]["jobs"][0]:
        ap(f"- Swarm records start {day_of(d['coverage']['jobs'][0])}, so only Claude compares week on week.")
    named = sorted(((b["cost"], k[0]) for k, b in bucket(cJ + cC, ["owner"]).items() if k[0] != TOKEN_NO_OWNER), reverse=True)[:3]
    if named and tc: ap("- Biggest spenders: " + ", ".join(f"{o} {fmt_usd(c)}" for c, o in named) + ".")
    bad = [j for j in cJ if j["success"] == 0]
    if bad: ap(f"- Waste: {len(bad)} of {len(cJ)} swarm jobs failed ({fmt_usd(sum(j['cost'] for j in bad))}).")
    if d["pressure"]: ap("- At or over 90% of quota: " + "; ".join(d["pressure"][:8]) + ".")
    ap("")
    for title, keys, mixed in (("## Spend by model", ["model"], True),
                               ("## Spend by provider / plan / model / route / effort", ["provider", "plan", "model", "route", "effort"], False),
                               ("## Spend by lane", ["lane"], True), ("## Spend by owner", ["owner"], True)):
        c, p = bucket(cJ, keys), bucket(pJ, keys)
        if mixed: _merge(c, bucket(cC, keys)); _merge(p, bucket(pC, keys))
        L += [title, *spend_table(c, p, keys), ""]

    ap("## Spend by Claude session (project / session id)")
    sc = bucket(cC, ["project", "session"])
    L += md_table(["project", "session", "cost", "tokens (excl cache)", "messages"],
             [md_row([owner_of(proj), sess[:12] or "-", fmt_usd(b["cost"]), fmt_tok(tok_excl_cache(b)), int(b["n"])])
              for (proj, sess), b in sorted(sc.items(), key=lambda kv: -kv[1]["cost"])[:12]])
    ap("")

    ap("## Top 10 spenders (7 d)")
    combined = [(b["cost"], "swarm owner", k[0], b) for k, b in bucket(cJ, ["owner"]).items()]
    combined += [(b["cost"], "Claude session", f"{owner_of(proj)} / {sess[:10] or '-'}", b) for (proj, sess), b in sc.items()]
    L += md_table(["#", "kind", "name", "cost", "share", "tokens"],
             [md_row([i, kind, name, fmt_usd(cost), f"{cost / tc * 100:.0f}%" if tc else "-", fmt_tok(tok_excl_cache(b))])
              for i, (cost, kind, name, b) in enumerate(sorted(combined, key=lambda x: -x[0])[:10], 1)])
    ap("")

    ap(f"## Changes since {change_date}")
    first = {}
    for r in d["jobs"] + d["claude"]:
        k = ("model", r["model"]); first[k] = min(first.get(k, r["day"]), r["day"])
    new_models = [(sum(x["cost"] for x in cJ + cC if x["model"] == m), m, day)
                  for (_, m), day in first.items() if day >= change_date]
    new_models = [x for x in new_models if x[0] >= 1]
    if new_models:
        ap("New models: " + ", ".join(f"**{m}** (from {day}, {fmt_usd(c)} in 7 d)" for c, m, day in sorted(new_models, reverse=True)) + ".")
    fo = {}
    for r in d["claude"]:
        fo[r["owner"]] = min(fo.get(r["owner"], r["day"]), r["day"])
    new_owners = sorted(((sum(x["cost"] for x in cC if x["owner"] == o), o) for o, day in fo.items() if day >= change_date), reverse=True)
    if new_owners: L += ["", "New owner folders: " + ", ".join(f"{o} ({fmt_usd(c)})" for c, o in new_owners[:8]) + "."]
    L += ["", "## Waste (7 d)"]
    fails, retries = bad, [j for j in cJ if j["attempt"] > 1]
    fail_cost, retry_cost = sum(j["cost"] for j in fails), sum(j["cost"] for j in retries)
    if not cJ:
        ap("- No swarm jobs in the window; nothing to score here.")
    else:
        by_cause = collections.defaultdict(lambda: [0, 0.0])
        for j in fails: by_cause[j["cause"] or "unknown"][0] += 1; by_cause[j["cause"] or "unknown"][1] += j["cost"]
        top = ", ".join(f"{c} {n}× ({fmt_usd(v)})" for c, (n, v) in sorted(by_cause.items(), key=lambda kv: -kv[1][1])[:4])
        ap(f"- Failed jobs: {len(fails)} of {len(cJ)} ({fail_cost / jc['cost'] * 100 if jc['cost'] else 0:.0f}% of swarm spend, {fmt_usd(fail_cost)}). Causes: {top or 'none'}.")
        ap(f"- Retries: {len(retries)} jobs on attempt >1, {fmt_usd(retry_cost)} (may overlap failed jobs).")
        unlanded = [j for j in cJ if j["cost"] and not j["success"]]
        if unlanded:
            worst = max(unlanded, key=lambda j: j["cost"]); ap(f"- Costliest failed job: {worst['job'] or worst['brief']} ({worst['owner']}, {fmt_usd(worst['cost'])}).")
    if d["pressure"]: ap("- Quota at or over 90%: " + "; ".join(d["pressure"][:8]) + ".")
    L += ["", "## Quota and meters", *(d["quota"] or ["No meter data found."]), "", "## Coverage and method"]
    jmin, jmax, jn = d["coverage"]["jobs"]; cmin, cmax, cn = d["coverage"]["claude"]
    win_jobs = cJ + pJ; s2 = sum(1 for j in win_jobs if j.get("schema2")); sid = sum(1 for j in win_jobs if j.get("sessions"))
    L += [f"- swarm {db_name} jobs: {jn} rows, {jmin} to {jmax}.",
          f"- Schema 2 columns used: provider/plan/model/route/effort and tok_* on {s2} of {len(win_jobs)} window jobs; session ids on {sid}.",
          f"- claude_usage table: {cn} day/model rows, {cmin} to {cmax}" + ("; used as the Claude source because transcripts were not read." if d["table_used"] else "; cross-check below.")]
    if d["claude"] and not d["table_used"] and d["table"]:
        by_day = collections.defaultdict(float); tab_day = collections.defaultdict(float)
        for r in d["claude"]: by_day[r["day"]] += r["cost"]
        for (day, _m), v in d["table"].items(): tab_day[day] += v[4]
        both = [x for x in by_day if x in tab_day and tab_day[x]]
        if both:
            diffs = [abs(by_day[x] - tab_day[x]) / tab_day[x] for x in both]
            ap(f"- Transcript scan vs claude_usage table: median day difference {sorted(diffs)[len(diffs) // 2] * 100:.0f}% across {len(both)} overlapping days.")
    L += ["- Tokens count input + output + cache write; cache reads are reported but excluded from the token total. Claude costs use the telemetry rate table; swarm costs are cost_usd as recorded (plan-billed lanes show $0).",
          f"- Sources: {db_name} (jobs, job_submitters, meter, claude_usage), ~/.claude/projects transcripts (streamed line by line, per-session totals), meters.json, provider_costs.tsv and the weekly limit file.", ""]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- opencode tokens/s (SPEED.tsv)
DB = config.site_path("opencode_db")
WINDOW_H, GAP_S, STOP = 24, 2.0, {401, 403, 429}
f2 = lambda x, nd=2: "" if x is None else f"{x:.{nd}f}"
NOW = lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")

def summarize(msgs):
    g = {}
    for p, m, x in msgs: g.setdefault((p, m), []).append(x)
    rs = []
    for (p, m), ms in sorted(g.items(), key=lambda kv: -len(kv[1])):
        tps = sorted(x["out"] / x["gen"] for x in ms if x["gen"] >= MIN_GEN_S and x["out"]); secs = [x["dur"] for x in ms if x["dur"]]
        rs.append(dict(provider=p, model=m, n=len(ms), med_tps=median(tps), p90_tps=percentile(tps, 0.9), med_s=median(secs), tokens=sum(x["total"] for x in ms), cost=sum(x["cost"] for x in ms)))
    return rs

def _speed_paths(db, out):
    return (db if db is not None else DB), (out if out is not None else pathlib.Path(PULSE["ROOT"]) / "SPEED.tsv")

def write_tsv(db=None, out=None, now=None):
    db, out = _speed_paths(db, out); now = time.time() if now is None else now
    rs = summarize(messages(db, int((now - WINDOW_H * 3600) * 1000))); ts = iso_minute(dt.datetime.fromtimestamp(now, dt.timezone.utc))
    out.write_text(tsv(["ts", "window_h", "provider", "model", "n", "med_tps", "p90_tps", "med_s", "tokens", "cost_usd"],
                        [[ts, WINDOW_H, r["provider"], r["model"], r["n"], f2(r["med_tps"]), f2(r["p90_tps"]), f2(r["med_s"]), r["tokens"], f"{r['cost']:.6f}"] for r in rs]))
    try:
        if out.parent == telemetry.ROOT: telemetry.log_speed(rs, ts)
    except Exception as exc: logging.getLogger(__name__).debug("speed log failed: %s", type(exc).__name__)
    return rs

def run_summary(db=None, out=None):
    db, out = _speed_paths(db, out)
    if not pathlib.Path(db).is_file(): return f"speed: skipped, no OpenCode database at {db}"
    try: rs = write_tsv(db, out)
    except Exception as e: return f"speed: not written: {type(e).__name__}"
    return f"speed: {sum(r['n'] for r in rs)} messages, {len(rs)} provider/model rows -> {out}"

def main(argv=None):
    """swarm tokens: write the token and quota report; read-only on every source."""
    tele, here = PULSE["telemetry"], PULSE["ROOT"]
    ap = argparse.ArgumentParser(prog="swarm tokens", description=__doc__)
    ap.add_argument("--db", type=pathlib.Path, default=token_db(here, tele))
    ap.add_argument("--out", type=pathlib.Path, default=here / "TOKEN_REPORT.md")
    ap.add_argument("--today", default=dt.date.today().isoformat())
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--since", help="list what changed since this day, YYYY-MM-DD (default: the start of the window)")
    ap.add_argument("--no-transcripts", action="store_true", help="use the claude_usage table only")
    a = ap.parse_args(argv)
    meters = (here / "meters.json", config.site_path("meters_file"))
    data = token_collect(a.today, a.days, a.db, not a.no_transcripts, None, meters, config.site_path("weekly_limit"), here / "provider_costs.tsv", tele)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(token_render(data, token_db(here, tele).name, a.since))
    print(a.out)
    return 0
