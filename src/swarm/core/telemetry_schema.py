"""Telemetry database schema, view SQL and versioned migrations; migrations reach flat row-fill helpers through the `T` mapping."""
import logging
import datetime as dt, os, pathlib, sqlite3

from swarm.core.config import NOOP_EXPECTED_KINDS
from swarm.core.paths import CHAIN
from swarm.core.telemetry_views import not_restart_sql, restart_sql, success_sql

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, provider TEXT, model TEXT, kind TEXT, repo TEXT, brief_type TEXT,
  queued TEXT, started TEXT, ended TEXT, dur_s REAL, wait_s REAL, ok INTEGER, fail_cause TEXT, success INTEGER, tokens_in INTEGER, tokens_out INTEGER,
  tps REAL, cost_usd REAL, landed INTEGER DEFAULT 0, cost_source TEXT);
CREATE INDEX IF NOT EXISTS jobs_lane_ended ON jobs(lane, ended);
CREATE TABLE IF NOT EXISTS meter (ts TEXT, lane TEXT, window TEXT, used_frac REAL, remaining REAL, spend REAL, PRIMARY KEY (ts, lane, window));
CREATE TABLE IF NOT EXISTS tune (ts TEXT, lane TEXT, old INTEGER, new INTEGER, reason TEXT, PRIMARY KEY (ts, lane));
CREATE TABLE IF NOT EXISTS lane_obs (ts TEXT, lane TEXT, running INTEGER, cap INTEGER, queued_for_lane INTEGER, queue_total INTEGER, max_parallel_seen INTEGER,
  n_429 INTEGER, n_quota_hold INTEGER, n_timeout INTEGER, n_provider_err INTEGER, ok INTEGER, done INTEGER, PRIMARY KEY (ts, lane));
CREATE TABLE IF NOT EXISTS account_flag (ts TEXT, lane TEXT, flag TEXT, value TEXT, PRIMARY KEY (ts, lane, flag));
CREATE TABLE IF NOT EXISTS plan (lane TEXT, plan_usd REAL, period TEXT, source TEXT, ts TEXT, PRIMARY KEY (lane, plan_usd, period));
CREATE TABLE IF NOT EXISTS speed (ts TEXT, provider TEXT, model TEXT, n INTEGER, med_tps REAL, p90_tps REAL, tokens INTEGER, cost REAL, PRIMARY KEY (ts, provider, model));
CREATE TABLE IF NOT EXISTS job_settings (id TEXT PRIMARY KEY, job TEXT, lane TEXT, started TEXT, model_eff TEXT, boost INTEGER, variant TEXT,
  speed TEXT, cap INTEGER, running INTEGER, price_mult REAL, load REAL, where_run TEXT, model_pin TEXT, frame TEXT, surge INTEGER, codemode INTEGER, spotlight INTEGER);
CREATE TABLE IF NOT EXISTS claude_usage (day TEXT, model TEXT, messages INTEGER, tokens_in INTEGER, tokens_out INTEGER, cache_read INTEGER, cache_write INTEGER, cost_usd REAL, PRIMARY KEY (day, model));
CREATE TABLE IF NOT EXISTS swarm_day (day TEXT, lane TEXT, model TEXT, sessions INTEGER, tokens_in INTEGER, tokens_out INTEGER, tokens_reasoning INTEGER,
  tokens_cache_read INTEGER, tokens_cache_write INTEGER, tokens_total INTEGER, cost_usd REAL, commits_landed INTEGER, code_added INTEGER, jobs_landed INTEGER,
  PRIMARY KEY (day, lane, model));
CREATE TABLE IF NOT EXISTS claude_usage_proj (day TEXT, project TEXT, model TEXT, messages INTEGER, tokens_in INTEGER, tokens_out INTEGER, cache_read INTEGER, cache_write INTEGER, cost_usd REAL, PRIMARY KEY (day, project, model));
CREATE TABLE IF NOT EXISTS claude_usage_proj_sess (day TEXT, project TEXT, sessions INTEGER, PRIMARY KEY (day, project));
"""
FAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS failures (job TEXT, lane TEXT, model TEXT, ts TEXT, cause TEXT, detail TEXT, brief_id TEXT,
  submitter TEXT, repo TEXT, brief_bytes INTEGER, brief_type TEXT, kind TEXT, has_lane_pin INTEGER, attempt INTEGER,
  parent TEXT, blame TEXT, brief_head TEXT, sub_cause TEXT, log_tail TEXT, PRIMARY KEY (job, lane, ts));
CREATE INDEX IF NOT EXISTS failures_ts ON failures(ts);
CREATE TABLE IF NOT EXISTS job_submitters (id TEXT PRIMARY KEY, submitter TEXT, brief_id TEXT);
CREATE TABLE IF NOT EXISTS failures_dedup (id INTEGER PRIMARY KEY);
"""
CAUSES = ("rate_limit", "quota", "timeout", "provider_error", "key_in_diff", "priv_report_in_diff", "noop", "tool_error", "bad_format", "other")

def nochange_sql(a="jobs"):
    """SQL expression for a build 'ok no-change' row (fail_cause=noop or ok with success=0, never a success); maintenance kinds are excluded."""
    ex = " OR ".join(f"{a}.job LIKE '{k}%'" for k in NOOP_EXPECTED_KINDS)
    return f"CASE WHEN {a}.brief_type='build' AND NOT ({ex}) AND ({a}.fail_cause='noop' OR ({a}.ok=1 AND {a}.success=0)) THEN 1 ELSE 0 END"

def agg(where="1", day="substr(ended,1,10)", keys="lane", label="day", group="1, 2"):   # the lane metric aggregate; where narrows (the rolling 24 h row), day names the bucket, keys adds dimensions
    c = ",".join(f"coalesce(sum(fail_cause='{k}'),0) {k}" for k in CAUSES)
    t = ",".join(f"coalesce(sum(brief_type='{k}'),0) {k}" for k in ("build", "review", "scan", "plan"))
    sx, nc = success_sql(), nochange_sql()
    base = f"max(1,count(*)-coalesce(sum({restart_sql()}),0))"
    return (f"SELECT {day} {label}, {keys}, count(*) jobs, coalesce(sum(ok),0) ok, round(100.0*sum(ok)/{base},1) ok_pct, "
            f"coalesce(sum(CASE WHEN {sx} THEN 1 ELSE 0 END),0) success, round(100.0*coalesce(sum(CASE WHEN {sx} THEN 1 ELSE 0 END),0)/{base},1) success_pct, "
            f"coalesce(sum({nc}),0) nochange, round(100.0*coalesce(sum({nc}),0)/{base},1) nochange_pct, {c}, "
            f"sum(tokens_in) tokens_in, sum(tokens_out) tokens_out, round(sum(cost_usd),4) cost_usd, {t}, "
            f"round(100.0*coalesce(sum(landed),0)/count(*),1) land_pct, round(avg(wait_s)) avg_wait_s, "
            f"round(avg(dur_s)) avg_run_s, coalesce(sum(landed),0) lands FROM jobs WHERE {where} GROUP BY {group}")
VIEW = "CREATE VIEW IF NOT EXISTS lane_day AS " + agg()
MODEL = "lane, coalesce(model_key, model, 'unknown') model"
MODEL_DAY_VIEW = "CREATE VIEW IF NOT EXISTS lane_model_day AS " + agg(keys=MODEL, group="1, 2, 3")
HOUR_VIEW = "CREATE VIEW IF NOT EXISTS lane_hour AS " + agg(day="substr(ended,1,13)", keys=MODEL, label="hour", group="1, 2, 3")

# lane_conc: ok_parallel = highest parallel count with >=95% ok (3+ jobs); onset_parallel = fewest running when a 429 came in 24 h.
# swarm_study: the token-usage study's daily series (tokens_excl_cache = input + output + reasoning; per landed commit = tokens_total/commits).
STUDY_VIEWS = """
CREATE VIEW IF NOT EXISTS swarm_study AS SELECT day, coalesce(sum(tokens_total),0) tokens_total, coalesce(sum(tokens_in+tokens_out+tokens_reasoning),0) tokens_excl_cache,
  coalesce(sum(commits_landed),0) commits_landed, coalesce(sum(jobs_landed),0) jobs_landed, coalesce(sum(code_added),0) code_added,
  CASE WHEN sum(commits_landed)>0 THEN round(1.0*sum(tokens_total)/sum(commits_landed)) END tokens_per_landed_commit FROM swarm_day GROUP BY day;
CREATE VIEW IF NOT EXISTS swarm_study_lane AS SELECT day, lane, coalesce(sum(tokens_total),0) tokens_total, coalesce(sum(tokens_in+tokens_out+tokens_reasoning),0) tokens_excl_cache,
  coalesce(sum(commits_landed),0) commits_landed, coalesce(sum(jobs_landed),0) jobs_landed, coalesce(sum(code_added),0) code_added,
  CASE WHEN sum(commits_landed)>0 THEN round(1.0*sum(tokens_total)/sum(commits_landed)) END tokens_per_landed_commit FROM swarm_day GROUP BY day, lane;
"""
LANDED_VIEWS = """
CREATE VIEW IF NOT EXISTS v_landed_cost AS
  SELECT l.brief_id, l.job_row_id, j.lane, coalesce(j.model_key, j.model_res, j.model) model, j.provider_key, j.billing,
    j.cost_source, coalesce(j.cost_usd, 0) cost_usd, j.list_usd, substr(coalesce(j.ended, l.ts), 1, 10) day,
    coalesce(j.tok_in_fresh, 0) + coalesce(j.tok_cache_read, 0) + coalesce(j.tok_cache_write, 0) + coalesce(j.tok_output, 0) tokens
  FROM lands l JOIN jobs j ON j.id = l.job_row_id;
CREATE VIEW IF NOT EXISTS v_landed_cost_day AS SELECT day, provider_key, count(*) landed_jobs, round(sum(cost_usd), 6) cost_usd, round(sum(list_usd), 6) list_usd, sum(tokens) tokens, round(sum(cost_usd) / nullif(count(*), 0), 6) cost_per_landed FROM v_landed_cost GROUP BY day, provider_key;
CREATE VIEW IF NOT EXISTS v_landed_model AS
  SELECT model, count(*) landed_jobs, round(sum(cost_usd), 6) cost_usd, round(sum(list_usd), 6) list_usd, sum(tokens) tokens,
    round(sum(cost_usd) / max(1, count(*)), 6) cost_per_landed, round(sum(cost_usd) / nullif(sum(tokens), 0), 9) usd_per_token
  FROM v_landed_cost GROUP BY model;
"""
VIEWS = """
CREATE VIEW IF NOT EXISTS lane_par AS SELECT lane, max_parallel_seen p, sum(done) done, sum(ok) ok, 100.0*sum(ok)/sum(done) ok_pct FROM lane_obs WHERE done>0 GROUP BY lane, p;
CREATE VIEW IF NOT EXISTS lane_conc AS SELECT l.lane,
  (SELECT max(p) FROM lane_par q WHERE q.lane=l.lane AND done>=3 AND ok_pct>=95) ok_parallel,
  (SELECT min(running) FROM lane_obs o WHERE o.lane=l.lane AND n_429>0 AND running>0 AND ts>=strftime('%Y-%m-%dT%H:%MZ', (SELECT max(ts) FROM lane_obs), '-24 hours')) onset_parallel
  FROM (SELECT DISTINCT lane FROM lane_obs) l;
CREATE VIEW IF NOT EXISTS failure_by_cause AS
  SELECT '24h' AS window, cause, blame, sub_cause, count(*) AS count, group_concat(DISTINCT lane) AS lanes FROM failures
    WHERE ts >= strftime('%Y-%m-%dT%H:%MZ', 'now', '-24 hours') GROUP BY cause, blame, sub_cause
  UNION ALL
  SELECT '7d' AS window, cause, blame, sub_cause, count(*), group_concat(DISTINCT lane) FROM failures
    WHERE ts >= strftime('%Y-%m-%dT%H:%MZ', 'now', '-7 days') GROUP BY cause, blame, sub_cause;
CREATE VIEW IF NOT EXISTS failure_by_submitter AS
  SELECT o.submitter, count(DISTINCT o.brief_id) AS briefs,
    (SELECT count(*) FROM failures f WHERE f.submitter=o.submitter) AS failures,
    round(100.0 * (SELECT count(DISTINCT f.brief_id) FROM failures f WHERE f.submitter=o.submitter AND f.blame!='restart') / max(1, count(DISTINCT o.brief_id)), 1) AS fail_pct,
    (SELECT cause FROM failures f WHERE f.submitter=o.submitter GROUP BY cause ORDER BY count(*) DESC, cause LIMIT 1) AS top_cause,
    (SELECT brief_id FROM failures f WHERE f.submitter=o.submitter ORDER BY ts DESC, job LIMIT 1) AS example_brief_id
  FROM job_submitters o GROUP BY o.submitter;
"""

# settings_summary: lane x configured model x lever x value for 24 h and 7 d, over job_settings levers boost/speed/variant/model_pin/frame/surge plus the job's thinking level.
# Grouped by jobs.model (stable across levers) so on vs off is one query; `models` lists each row's effective models.
SETTINGS_VIEW = f"""
CREATE VIEW IF NOT EXISTS settings_summary AS
WITH lever(lever) AS (SELECT 'boost' UNION ALL SELECT 'speed' UNION ALL SELECT 'variant' UNION ALL SELECT 'model_pin' UNION ALL SELECT 'frame' UNION ALL SELECT 'surge' UNION ALL SELECT 'codemode' UNION ALL SELECT 'spotlight' UNION ALL SELECT 'thinking'),
x AS (
  SELECT j.lane, j.model, j.ended, j.ok, j.fail_cause, j.tps, j.cost_usd, coalesce(j.tokens_in,0)+coalesce(j.tokens_out,0) tokens, s.model_eff, l.lever,
    CASE l.lever WHEN 'boost' THEN CASE WHEN s.boost=1 THEN 'on' ELSE 'off' END
                 WHEN 'speed' THEN coalesce(nullif(s.speed,''),'off')
                 WHEN 'variant' THEN coalesce(nullif(s.variant,''),'off')
                 WHEN 'thinking' THEN coalesce(nullif(j.effort,''),'provider default')
                 WHEN 'frame' THEN coalesce(nullif(s.frame,''),'off')
                 WHEN 'surge' THEN CASE WHEN s.surge=1 THEN 'on' ELSE 'off' END
                 WHEN 'codemode' THEN CASE WHEN s.codemode=1 THEN 'on' ELSE 'off' END
                 WHEN 'spotlight' THEN CASE WHEN s.spotlight=1 THEN 'on' ELSE 'off' END
                 ELSE coalesce(nullif(s.model_pin,''),'off') END value
  FROM job_settings s JOIN jobs j ON j.id=s.id CROSS JOIN lever l
  WHERE j.ended>=strftime('%Y-%m-%dT%H:%MZ','now','-7 days'))
SELECT '24h' win, lane, lever, value, model, group_concat(DISTINCT model_eff) models, count(*) jobs,
  round(100.0*sum(ok)/max(1,count(*)-coalesce(sum({restart_sql('x')}),0)),1) ok_pct,
  round(median(tps),2) med_tps, round(sum(cost_usd)/max(1,sum(ok)),4) cost_per_ok, round(avg(tokens)) tokens_per_job
  FROM x WHERE ended>=strftime('%Y-%m-%dT%H:%MZ','now','-24 hours') GROUP BY lane, model, lever, value
UNION ALL
SELECT '7d', lane, lever, value, model, group_concat(DISTINCT model_eff), count(*),
  round(100.0*sum(ok)/max(1,count(*)-coalesce(sum({restart_sql('x')}),0)),1),
  round(median(tps),2), round(sum(cost_usd)/max(1,sum(ok)),4), round(avg(tokens))
  FROM x GROUP BY lane, model, lever, value
ORDER BY win, lane, lever, value, model;
"""

class _Median:   # SQLite has no median(); the settings_summary view and `swarm sql` need one
    def __init__(self): self.v = []
    def step(self, x):
        if x is not None: self.v.append(x)
    def finalize(self):
        v = sorted(self.v); n = len(v)
        return (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2) if n else None

NO_USAGE_TOOLS = ("devin", "claude", "subq", "hamster", "grok")

# ---- views: plain SQL (window-function medians), so sqlite3 alone can read them
_AGO = "strftime('%Y-%m-%dT%H:%MZ','now','-{}')"
_WIN = f"(SELECT '24h' win, {_AGO.format('24 hours')} cut UNION ALL SELECT '48h', {_AGO.format('48 hours')} cut UNION ALL SELECT '7d', {_AGO.format('7 days')})"
COVER = ("provider_key", "model_res", "effort", "tok_in_fresh", "tok_cache_read", "tok_cache_write", "tok_output", "tok_reasoning", "gen_s", "cost_usd", "success", "wait_s", "head_sha")
_USAGE = ("model_res", "tok_in_fresh", "tok_cache_read", "tok_cache_write", "tok_output", "tok_reasoning", "gen_s")
GAP_COVER = ("model", "thinking", "fast", "billing")

def _grouped(name, keys, aggs, med=(), p90=()):
    """CREATE VIEW over v_attempts grouped by keys ('col alias' pairs); med/p90 name columns to rank ('col alias' renames the output)."""
    part = ", ".join(k.split()[0] for k in keys); pairs = [(m.split()[0], m.split()[-1]) for m in med]
    ranks = "".join(f", row_number() OVER (PARTITION BY {part} ORDER BY {c} IS NULL, {c}) rn_{m}, count({c}) OVER (PARTITION BY {part}) n_{m}" for c, m in pairs)
    cols = list(aggs)
    for c, m in pairs:
        cols.append(f"round(avg(CASE WHEN rn_{m} IN ((n_{m}+1)/2, (n_{m}+2)/2) THEN {c} END),2) med_{m}")
        if m in p90: cols.append(f"round(max(CASE WHEN rn_{m}=(9*n_{m}+9)/10 THEN {c} END),2) p90_{m}")
    return f"CREATE VIEW {name} AS SELECT {', '.join(keys)}, {', '.join(cols)} FROM (SELECT *{ranks} FROM v_attempts) GROUP BY {part}"

def _pct(x, alias): return f"round(100.0*sum({x})/nullif(count({x}),0),1) {alias}"

# v_attempts_all is the one row-per-attempt projection the views and export share (plain SQL over jobs, usable as a CTE on a read-only db).
V_ATTEMPTS_ALL = f"""SELECT j.id, j.job, j.lane, coalesce(j.provider_key,'unknown') provider, coalesce(j.plan_name,'unknown') plan,
      coalesce(j.model_key,'unknown') model, coalesce(j.brief_type,'') brief_type, j.brief_id, j.attempt_no, j.effort, j.fast, j.boost, j.where_run, j.speed_basis,
      j.ended, j.fail_cause, j.landed, j.cost_usd, j.cost_source, j.list_usd, j.prov, j.tokens_in, j.tokens_out, j.wait_s, j.provider_key, j.model_res, j.billing,
      j.tok_in_fresh, j.tok_cache_read, j.tok_cache_write, j.tok_output, j.tok_reasoning, j.gen_s, j.write_tps, j.ttft_s, j.success, j.head_sha, CASE WHEN {not_restart_sql('j')} THEN coalesce(j.success,j.ok) END sx,
      CASE WHEN j.gen_s>0 THEN j.gen_tokens/j.gen_s END tok_s, CASE WHEN j.gen_s>0 AND j.speed_basis='msg_net' THEN j.gen_tokens/j.gen_s END net_tok_s, CASE WHEN j.dur_s>0 THEN j.tokens_out/j.dur_s END wall_tok_s,
      CASE WHEN {not_restart_sql('j')} THEN j.dur_s END run_s,
      CASE WHEN coalesce(j.success,j.ok)=1 AND row_number() OVER (PARTITION BY coalesce(j.brief_id,j.id) ORDER BY coalesce(j.success,j.ok)=1 DESC, j.ended DESC, j.rowid DESC)=1
        THEN strftime('%s',j.ended)-strftime('%s',(SELECT min(q.queued) FROM jobs q WHERE q.brief_id=j.brief_id)) END brief_s,
      CASE WHEN json_extract(j.prov,'$.provider_key')='inferred' THEN CASE WHEN j.where_run='box' THEN 'row predates capture (box db destroyed)' ELSE 'row predates capture' END END old_why,
      (SELECT tool FROM lane_hist h WHERE h.lane=j.lane ORDER BY h.ts DESC LIMIT 1) tool
      FROM jobs j"""

def _views():
    yield f"CREATE VIEW v_attempts_all AS {V_ATTEMPTS_ALL}"
    yield f"CREATE VIEW v_attempts AS SELECT w.win, a.* FROM v_attempts_all a JOIN {_WIN} w ON a.ended>=w.cut"
    yield f"""CREATE VIEW v_box_group AS WITH b AS (SELECT w.win, CASE WHEN coalesce(j.group_id,'')='' THEN 'ungrouped' ELSE 'grouped' END grouping, j.id, CASE WHEN coalesce(j.group_id,'')='' THEN j.id ELSE j.group_id END setup_key, j.setup_s, CASE WHEN j.group_id IS NOT NULL AND j.setup_s IS NOT NULL THEN 1 ELSE 0 END covered, CASE WHEN j.tok_in_fresh IS NOT NULL OR j.tok_output IS NOT NULL THEN coalesce(j.tok_in_fresh,0)+coalesce(j.tok_output,0) END tok, coalesce(j.landed,0) landed FROM jobs j JOIN {_WIN} w ON j.ended>=w.cut WHERE coalesce(j.where_run,'') NOT IN ('', 'host', 'local')), s AS (SELECT win, grouping, setup_key, max(setup_s) setup_s FROM b WHERE covered=1 GROUP BY 1,2,3) SELECT b.win, b.grouping, count(*) jobs, sum(b.covered) covered_jobs, round(1.0*(SELECT sum(s.setup_s) FROM s WHERE s.win=b.win AND s.grouping=b.grouping)/nullif(sum(b.covered),0),1) setup_s_per_brief, round(1.0*sum(b.tok)/nullif(sum(b.landed),0)) tokens_per_landed_brief, round(100.0*count(*)/(SELECT count(*) FROM b x WHERE x.win=b.win),1) box_share_pct, round(100.0*sum(b.covered)/nullif(count(*),0),1) coverage_pct FROM b GROUP BY b.win, b.grouping"""
    yield _grouped("v_provider", ("win", "provider", "plan", "model", "lane", "brief_type"), (
        "count(*) attempts", "count(sx) n", "count(DISTINCT brief_id) briefs", _pct("sx", "success_pct"),
        "count(CASE WHEN attempt_no=1 THEN sx END) n_first_try", _pct("CASE WHEN attempt_no=1 THEN sx END", "first_try_success_pct"),
        "CASE WHEN brief_type='build' THEN sum(landed) END lands",
        "CASE WHEN brief_type='build' THEN round(100.0*sum(landed)/nullif(count(DISTINCT brief_id),0),1) END land_pct",
        "count(net_tok_s) n_tok_s", "CASE WHEN count(sx)<10 THEN 'n<10' WHEN count(net_tok_s)=0 THEN 'no speed data' END note"),
        med=("net_tok_s tok_s", "run_s", "wait_s", "brief_s"), p90=("run_s",))
    yield _grouped("v_speed", ("win", "provider", "model", "brief_type", "effort", "fast", "boost", "where_run", "speed_basis"),
        ("count(tok_s) n", "count(*) attempts", _pct("sx", "success_pct")), med=("tok_s", "wall_tok_s"), p90=("tok_s",))
    toks = "CASE WHEN count(tokens_in)+count(tokens_out)>0 THEN sum(coalesce(tokens_in,0)+coalesce(tokens_out,0)) END"
    yield _grouped("v_cost", ("win", "provider", "plan", "brief_type"), (
        "count(*) attempts", "sum(CASE WHEN cost_source='reported' THEN cost_usd END) cash_reported_usd",
        "sum(CASE WHEN cost_source='estimated' THEN cost_usd END) cash_estimated_usd",
        "group_concat(DISTINCT json_extract(prov,'$.cost_usd')) estimate_bound", "sum(list_usd) list_usd",
        "round(100.0*sum(cost_usd IS NULL)/count(*),1) pct_cost_null", "count(tokens_out) n_tokens",
        f"round(1.0*{toks}/nullif(sum(sx),0)) tokens_per_success", f"round(1.0*{toks}/nullif(sum(landed),0)) tokens_per_land"))
    yield """CREATE VIEW v_cost_day AS SELECT substr(j.ended,1,10) day, coalesce(j.provider_key,'unknown') provider, coalesce(j.plan_name,'unknown') plan, count(*) attempts, sum(CASE WHEN coalesce(j.success,j.ok)=1 THEN 1 ELSE 0 END) ok_jobs, sum(coalesce(j.cost_usd,0)) cost_usd, round(sum(coalesce(j.cost_usd,0))/nullif(count(*),0),4) cost_per_job, sum(coalesce(j.landed,0)) landed_jobs, sum(CASE WHEN coalesce(j.landed,0)=1 THEN coalesce(j.cost_usd,0) ELSE 0 END) landed_cost_usd, round(sum(CASE WHEN coalesce(j.landed,0)=1 THEN coalesce(j.cost_usd,0) ELSE 0 END)/nullif(sum(CASE WHEN coalesce(j.landed,0)=1 THEN 1 ELSE 0 END),0),4) cost_per_landed FROM jobs j WHERE j.ended IS NOT NULL AND j.ended<>'' GROUP BY day, provider, plan"""
    yield """CREATE VIEW v_plan_cost_day AS SELECT substr(h.ts,1,10) day, h.provider_key provider, h.lane, h.plan_usd, h.plan_period, round(h.plan_usd/CASE h.plan_period WHEN 'day' THEN 1 WHEN 'week' THEN 7 WHEN 'month' THEN 30 WHEN 'year' THEN 365 ELSE 30 END,6) plan_usd_per_day FROM lane_hist h WHERE h.plan_usd>0"""
    mine = "j.provider_key=p.provider_key AND j.plan_name=p.plan"
    lanes = "(SELECT lane FROM lane_hist h WHERE h.provider_key=p.provider_key AND h.billing='plan')"
    used = lambda ws: f"(SELECT round(100*used_frac,1) FROM meter m WHERE m.lane IN {lanes} AND m.window IN ({ws}) ORDER BY m.ts DESC LIMIT 1)"
    d7, d1 = f"j.ended>={_AGO.format('7 days')}", f"j.ended>={_AGO.format('24 hours')}"
    fee = "p.plan_usd*7.0/CASE p.plan_period WHEN 'day' THEN 1 WHEN 'week' THEN 7 WHEN 'year' THEN 365 ELSE 30 END"
    cnt = lambda what, where: f"(SELECT {what} FROM jobs j WHERE {mine} AND {where})"
    ok = "coalesce(j.success,j.ok)=1"
    yield f"""CREATE VIEW v_plan_use AS WITH p AS (SELECT DISTINCT provider_key, plan_usd, plan_period,
        provider_key||' $'||printf('%g',plan_usd)||'/'||coalesce(plan_period,'month') plan FROM lane_hist h
        WHERE billing='plan' AND plan_usd>0 AND ts=(SELECT max(ts) FROM lane_hist x WHERE x.lane=h.lane))
      SELECT p.provider_key provider, p.plan, p.plan_usd, {cnt('count(DISTINCT brief_id)', d1)} briefs_24h, {cnt('count(DISTINCT brief_id)', d7)} briefs_7d,
        round(100.0*{cnt('count(DISTINCT brief_id)', d7)}/nullif((SELECT count(DISTINCT brief_id) FROM jobs j WHERE {d7}),0),1) brief_share_pct_7d,
        round({fee},2) fee_prorated_usd_7d, round({fee}/nullif({cnt('count(*)', d7 + ' AND ' + ok)},0),4) fee_per_success_usd,
        round({fee}/nullif({cnt('sum(landed)', d7)},0),4) fee_per_land_usd,
        {used("'monthly','pass'")} used_month_pct, {used("'weekly7d'")} used_week_pct, {used("'window5h','rolling5h','session'")} used_short_pct,
        (SELECT max(ts) FROM meter m WHERE m.lane IN {lanes}) meter_read_at,
        CASE WHEN (SELECT max(ts) FROM meter m WHERE m.lane IN {lanes}) IS NULL THEN 'no meter'
             WHEN (SELECT max(ts) FROM meter m WHERE m.lane IN {lanes})<{_AGO.format('24 hours')} THEN 'stale >24h' END meter_note,
        (SELECT max(ts) FROM failures f WHERE f.lane IN {lanes} AND f.cause IN ('quota','rate_limit')) last_quota_fail_at,
        (SELECT round(100.0*sum(sx)/nullif(count(sx),0),1) FROM v_attempts a WHERE a.win='7d' AND a.provider=p.provider_key AND a.plan=p.plan) success_pct_7d,
        (SELECT round(avg(net_tok_s),2) FROM (SELECT a.net_tok_s, a.provider, a.plan, row_number() OVER (PARTITION BY a.provider, a.plan ORDER BY a.net_tok_s) rn, count(*) OVER (PARTITION BY a.provider, a.plan) n
           FROM v_attempts a WHERE a.win='7d' AND a.net_tok_s IS NOT NULL) m2 WHERE m2.provider=p.provider_key AND m2.plan=p.plan AND rn IN ((n+1)/2, (n+2)/2)) med_tok_s_7d,
        {cnt('sum(landed)', d7)} lands_7d,
        'fee per success mostly shows how full the plan is'||CASE WHEN p.provider_key='fireworks' THEN '; overage cash not recorded' ELSE '' END note
      FROM p ORDER BY p.plan_usd"""
    yield """CREATE VIEW v_failures AS SELECT win, provider, model, brief_type, fail_cause cause, blame, count(*) n, max(attempts) attempts,
      round(100.0*count(*)/max(attempts),1) pct FROM (SELECT a.*, count(*) OVER (PARTITION BY win, provider, model, brief_type) attempts,
        (SELECT f.blame FROM failures f WHERE f.job=a.job AND f.lane=a.lane AND abs(strftime('%s',f.ts)-strftime('%s',a.ended))<=180 LIMIT 1) blame FROM v_attempts a)
      WHERE fail_cause IS NOT NULL GROUP BY win, provider, model, brief_type, fail_cause, blame"""
    gap = {
        "model": ("a.model IS NULL OR a.model IN ('','unknown','alias:auto')",
                  "coalesce(a.old_why, CASE WHEN a.model='alias:auto' THEN 'provider alias only; model not reported' ELSE 'model not captured' END)"),
        "thinking": ("a.effort IS NULL OR a.effort IN ('','default')",
                     "coalesce(a.old_why, CASE WHEN a.effort='default' THEN 'old default placeholder; level not recorded' ELSE 'thinking level not captured' END)"),
        "fast": ("a.fast IS NULL", "coalesce(a.old_why, 'fast lever not captured')"),
        "billing": ("a.billing IS NULL OR a.billing=''", "coalesce(a.old_why, 'billing class not captured')"),
    }
    cols = []
    for c in COVER:
        why = "a.old_why"
        if c in _USAGE: why = f"coalesce(a.old_why, CASE WHEN a.tool IN {NO_USAGE_TOOLS} THEN 'tool reports no usage' WHEN a.sx=0 THEN 'failed attempt, no usage' END)"
        if c == "head_sha": why = "coalesce(a.old_why, CASE WHEN a.sx=0 THEN 'failed attempt, no receipt' END)"
        cols.append((c, f"a.id IS NOT NULL AND a.{c} IS NULL", why, " AND a.brief_type='build'" if c == "head_sha" else ""))
    cols += [(c, f"a.id IS NOT NULL AND ({m})", w, "") for c, (m, w) in gap.items()]
    parts = [f"""SELECT l.win, l.lane, '{c}' column_name, count(a.id) n, CASE WHEN count(a.id)>0 THEN sum({miss}) END nulls,
          round(100.0*sum({miss})/nullif(count(a.id),0),1) null_pct, sum({miss} AND {why} IS NULL) unexplained, group_concat(DISTINCT CASE WHEN {miss} THEN {why} END) reason
          FROM (SELECT w.win, x.lane FROM {_WIN} w, (SELECT lane FROM lane_hist UNION SELECT lane FROM jobs) x) l
          LEFT JOIN v_attempts a ON a.win=l.win AND a.lane=l.lane{extra} GROUP BY l.win, l.lane"""
             for c, miss, why, extra in cols]
    yield "CREATE VIEW v_coverage AS " + " UNION ALL ".join(parts)
    yield WASTE_VIEW

# WASTE_VIEW: one row per UTC day x cause = jobs that did not land, with the tokens and hours they burned. A job that
# landed is never waste; the causes are checked in order so each job lands in exactly one bucket, unknown last. An ok
# review, scan or plan delivered its result without landing, so it is left out unless it is duplicate/dropped/person/failed.
WASTE_VIEW = """CREATE VIEW IF NOT EXISTS v_waste_day AS
WITH j AS (
  SELECT substr(j.ended,1,10) day, j.id, coalesce(j.landed,0) landed, coalesce(j.brief_type,'') bt,
    coalesce(j.tokens_in,0)+coalesce(j.tokens_out,0) tokens, coalesce(j.dur_s,0)/3600.0 hours,
    CASE WHEN coalesce(j.success,j.ok)=1 THEN 1 ELSE 0 END sx, coalesce(j.fail_cause,'') fc, coalesce(j.drop_reason,'') dr,
    (SELECT l.outcome FROM lands l WHERE l.brief_id=coalesce(j.brief_id,j.job) OR l.job_row_id=j.id ORDER BY l.ts DESC LIMIT 1) outcome
  FROM jobs j WHERE coalesce(j.ended,'')<>'')
SELECT day, cause, count(*) jobs, sum(tokens) tokens, round(sum(hours),2) hours FROM (
  SELECT day, CASE
    WHEN outcome='duplicate' OR dr LIKE 'dup-of%' OR dr LIKE 'superseded-by%' OR dr LIKE 'carried-by%' THEN 'duplicate'
    WHEN dr='operator' OR dr LIKE 'operator:%' OR fc IN ('input_required','needs_person','awaiting_person') THEN 'person'
    WHEN dr<>'' OR fc='dropped' THEN 'dropped'
    WHEN sx=0 OR (fc<>'' AND fc<>'noop') THEN 'failed'
    WHEN bt IN ('review','scan','plan') AND sx=1 THEN NULL
    ELSE 'unknown' END cause,
    tokens, hours
  FROM j WHERE landed=0) WHERE cause IS NOT NULL GROUP BY day, cause;"""

# ---- migration: PRAGMA user_version; every later schema or view change appends an entry here
NEW_JOB_COLS = dict(brief_id="TEXT", attempt_no="INTEGER", provider_key="TEXT", route="TEXT", billing="TEXT", plan_name="TEXT", plan_usd="REAL",
    model_req="TEXT", model_res="TEXT", model_key="TEXT", effort="TEXT", fast="INTEGER", boost="INTEGER", where_run="TEXT",
    tok_in_fresh="INTEGER", tok_cache_read="INTEGER", tok_cache_write="INTEGER", tok_output="INTEGER", tok_reasoning="INTEGER", tok_cache_combined="INTEGER",
    gen_s="REAL", gen_tokens="INTEGER", speed_basis="TEXT", base_sha="TEXT", head_sha="TEXT", session_ids="TEXT", prov="TEXT",
    mem_peak_kb="INTEGER", cpu_s="REAL", box_mem_peak_kb="INTEGER", box_cpu_s="REAL", drop_reason="TEXT")
TABLES_2 = """
CREATE TABLE IF NOT EXISTS lane_hist (lane TEXT, ts TEXT, provider_key TEXT, route TEXT, billing TEXT, model TEXT, plan_usd REAL, plan_period TEXT,
  tool TEXT, active INTEGER, source TEXT, PRIMARY KEY (lane, ts));
CREATE TABLE IF NOT EXISTS lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, basis TEXT, ts TEXT, proof_ts TEXT);
CREATE INDEX IF NOT EXISTS jobs_brief ON jobs(brief_id);
"""

def _stmts(script): return [s.rstrip().rstrip(";") for s in script.split(";\n") if s.strip()]

def _exec(con, script):
    for s in _stmts(script): con.execute(s)

def _add_cols(con, table, cols):
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None: return set()
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    for c, typ in cols.items():
        if c not in have: con.execute(f"ALTER TABLE {table} ADD COLUMN {c} {typ}")
    return set(cols) - have

def _drop_views(con):
    for v, in con.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall(): con.execute(f"DROP VIEW {v}")

def _create_views(con, scripts):
    for script in scripts: _exec(con, script)
    for s in _views(): con.execute(s)

def _m1(con, T=None):
    _exec(con, SCHEMA + FAIL_SCHEMA)
    _drop_views(con)
    _add_cols(con, "failures", dict(sub_cause="TEXT", log_tail="TEXT"))
    _add_cols(con, "job_settings", dict(model_pin="TEXT", frame="TEXT", surge="TEXT"))
    if "success" in _add_cols(con, "jobs", dict(cost_source="TEXT", list_usd="REAL", success="INTEGER")): T["_backfill_success"](con)
    _add_cols(con, "jobs", NEW_JOB_COLS)
    _exec(con, TABLES_2)
    _create_views(con, (VIEW, VIEWS, SETTINGS_VIEW, STUDY_VIEWS))
    if con.execute("SELECT 1 FROM failures_dedup").fetchone() is None:
        T["_dedupe_failures"](con); con.execute("INSERT OR IGNORE INTO failures_dedup (id) VALUES (1)")
    now, lanes = dt.datetime.now(dt.timezone.utc), T["_cfg_lanes"]()   # the cheap fill: no opencode.db
    T["_seed_plan_hist"](con, lanes, now)
    if con.execute("SELECT 1 FROM jobs LIMIT 1").fetchone():   # a new db has nothing to fill; ingest seeds lane_hist from its own lanes
        T["sync_lanes"](con, lanes, now); T["fill"](con, lanes); T["number_attempts"](con); T["_legacy_lands"](con, now)

def _m2(con, T=None):
    _exec(con, LANDED_VIEWS)

def _m3(con, T=None):
    """Repair legacy token columns: old box lines carry one combined cache, old box rows stored fresh+cache in tokens_in."""
    have = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    if {"tok_cache_read", "tok_cache_combined"} <= have:
        con.execute("UPDATE jobs SET tok_cache_read=tok_cache_combined WHERE tok_cache_read IS NULL AND tok_cache_combined IS NOT NULL")
    if "tok_in_fresh" in have and "tokens_in" in have:
        con.execute("""UPDATE jobs SET tok_in_fresh=CASE
            WHEN tokens_in IS NULL THEN NULL
            WHEN (where_run IN ('box','agent37') OR coalesce(prov,'') LIKE '%box log backfill%')
                 AND coalesce(tok_cache_read,tok_cache_combined,0)>0
                 AND tokens_in>=coalesce(tok_cache_read,tok_cache_combined,0)
              THEN tokens_in-coalesce(tok_cache_read,tok_cache_combined,0)
            ELSE tokens_in END
            WHERE tok_in_fresh IS NULL""")
    if "tok_output" in have and "tokens_out" in have:
        con.execute("UPDATE jobs SET tok_output=max(0,tokens_out-coalesce(tok_reasoning,0)) WHERE tok_output IS NULL AND tokens_out IS NOT NULL")
    _fill_callers(con, T)

def _m4(con, T=None):
    """Add job_settings.host_reason."""
    _add_cols(con, "job_settings", dict(host_reason="TEXT"))

def _m5(con, T=None):
    """Rebuild lane_day."""
    con.execute("DROP VIEW IF EXISTS lane_day"); con.execute(VIEW)

def _m6(con, T=None):
    """Views v2 with 48 h windows and gap coverage."""
    _drop_views(con); _create_views(con, (VIEW, VIEWS, SETTINGS_VIEW, STUDY_VIEWS, LANDED_VIEWS))

def _m7(con, T=None):
    """Rebuild lane_conc."""
    con.execute("DROP VIEW IF EXISTS lane_conc"); con.execute(next(s for s in _stmts(VIEWS) if "VIEW IF NOT EXISTS lane_conc" in s))

def _fill_callers(con, T):
    _add_cols(con, "jobs", dict(caller="TEXT"))
    for rid, job in con.execute("SELECT id, job FROM jobs WHERE caller IS NULL").fetchall():
        if caller := T["caller_of"](T["brief_text_at"](T["ROOT"], job) or T["brief_text_at"](T["ROOT"], T["_base"](job))):
            con.execute("UPDATE jobs SET caller=? WHERE id=?", (caller, rid))

def _m8(con, T=None):
    """Fill jobs.caller for dbs migrated before the column existed."""
    _fill_callers(con, T)

def _m9(con, T=None):
    """Add per-job resources columns (peak RSS and CPU seconds, host and box)."""
    _add_cols(con, "jobs", dict(mem_peak_kb="INTEGER", cpu_s="REAL", box_mem_peak_kb="INTEGER", box_cpu_s="REAL"))

def _m10(con, T=None):
    """Time every maintenance step (table step, view v_step), and give jobs taken within two minutes the wait of 0 they lost to rounding."""
    con.execute("CREATE TABLE IF NOT EXISTS step (ts TEXT, step TEXT, wall_s REAL, cpu_s REAL)")
    con.execute("CREATE INDEX IF NOT EXISTS step_ts ON step(ts)")
    con.execute("DROP VIEW IF EXISTS lane_day"); con.execute(VIEW)   # its no-change column now leaves triage jobs out
    con.execute("DROP VIEW IF EXISTS v_step")
    con.execute(f"CREATE VIEW v_step AS SELECT win, step, count(*) n, round(avg(wall_s),1) avg_wall_s, round(max(wall_s),1) max_wall_s, "
                f"round(sum(wall_s)) wall_s, round(sum(cpu_s)) cpu_s FROM step JOIN {_WIN} ON ts>=cut GROUP BY win, step")
    con.execute("UPDATE jobs SET wait_s=0 WHERE wait_s IS NULL AND strftime('%s',queued)-strftime('%s',started) BETWEEN 0 AND 120")

def _m11(con, T=None):
    """Add job_settings.codemode and its settings_summary lever."""
    _add_cols(con, "job_settings", dict(codemode="INTEGER"))
    con.execute("DROP VIEW IF EXISTS settings_summary"); con.execute(SETTINGS_VIEW)

def _m12(con, T=None):
    """Add job_settings.spotlight (the spotlight canary arm) and its settings_summary lever."""
    _add_cols(con, "job_settings", dict(spotlight="INTEGER"))
    con.execute("DROP VIEW IF EXISTS settings_summary"); con.execute(SETTINGS_VIEW)

def _m13(con, T=None):
    """Per-hour and per-lane/model metrics from the same jobs rows; lane_day gains run time and land count."""
    con.execute("DROP VIEW IF EXISTS lane_day"); con.execute(VIEW)
    con.execute(MODEL_DAY_VIEW); con.execute(HOUR_VIEW)

def _m14(con, T=None):
    """Add jobs.tool_calls, the OpenCode 2 JSONL tool_use count."""
    _add_cols(con, "jobs", dict(tool_calls="INTEGER"))

def _all_views(con):
    """Drop and recreate every view from the current SQL: the shared sets, the model/hour views and v_step."""
    _drop_views(con); _create_views(con, (VIEW, VIEWS, SETTINGS_VIEW, STUDY_VIEWS, LANDED_VIEWS))
    con.execute(MODEL_DAY_VIEW); con.execute(HOUR_VIEW)
    con.execute("DROP VIEW IF EXISTS v_step")
    con.execute(f"CREATE VIEW v_step AS SELECT win, step, count(*) n, round(avg(wall_s),1) avg_wall_s, round(max(wall_s),1) max_wall_s, "
                f"round(sum(wall_s)) wall_s, round(sum(cpu_s)) cpu_s FROM step JOIN {_WIN} ON ts>=cut GROUP BY win, step")

def _m15(con, T=None):
    """Cover every token column in v_coverage: cache write and reasoning rows join the projection and the alarm set."""
    _all_views(con)

def _m16(con, T=None):
    """Add the thinking level as a settings_summary lever."""
    con.execute("DROP VIEW IF EXISTS settings_summary"); con.execute(SETTINGS_VIEW)

def _m17(con, T=None):
    """lands.proof_ts keeps the time landing was proven; lands.ts becomes the merge commit's time (old rows: backfill from merge_sha)."""
    _add_cols(con, "lands", dict(proof_ts="TEXT"))
    con.execute("UPDATE lands SET proof_ts=coalesce(proof_ts, ts) WHERE proof_ts IS NULL")

def _m18(con, T=None):
    """Add jobs.box_provider and jobs.box_id: which sandbox (agent37, ssh, devin) and which box id ran the job; NULL-only backfill from STATUS in ingest."""
    _add_cols(con, "jobs", dict(box_provider="TEXT", box_id="TEXT"))

def _m19(con, T=None):
    """Add jobs.usage_note (explicit unsupported/no-data marker) and host_meter (sar load/cpu/mem/disk/slot history)."""
    _add_cols(con, "jobs", dict(usage_note="TEXT"))
    con.execute("CREATE TABLE IF NOT EXISTS host_meter (host TEXT, ts TEXT, load1 REAL, load5 REAL, load15 REAL, cpu_pct REAL, mem_pct REAL, disk_pct REAL, disk_io_pct REAL, slots_used INTEGER, source TEXT, PRIMARY KEY (host, ts))")

def _m20(con, T=None):
    con.execute("DROP VIEW IF EXISTS v_coverage"); con.execute(next(s for s in _views() if s.startswith("CREATE VIEW v_coverage ")))

def _m21(con, T=None):
    """Add jobs.tokens_est: brief/answer-byte token estimate for tools whose reply/balance API exposes no usage; never summed with measured tokens_in/tokens_out."""
    _add_cols(con, "jobs", dict(tokens_est="INTEGER"))

def _m22(con, T=None):
    """Exclude both split landing phases from build no-change counts."""
    for name in ("lane_model_day", "lane_hour"): con.execute(f"DROP VIEW IF EXISTS {name}")
    _m13(con, T)

def _m23(con, T=None):
    """Add jobs.group_id/setup_s and the grouped-vs-ungrouped box cost view."""
    _add_cols(con, "jobs", dict(group_id="TEXT", setup_s="REAL")); con.execute("DROP VIEW IF EXISTS v_box_group"); con.execute(next(s for s in _views() if s.startswith("CREATE VIEW v_box_group ")))

def _m24(con, T=None):
    """Store the whole queue depth on every lane_obs snapshot (queued_for_lane counts only pinned lanes)."""
    _add_cols(con, "lane_obs", dict(queue_total="INTEGER"))

def _m25(con, T=None):
    """Add lands.outcome: NULL is landed (every row before 2026-12-27, never rewritten); 'no change' or 'duplicate' rows do not count as landed."""
    _add_cols(con, "lands", dict(outcome="TEXT"))

def _m26(con, T=None):
    """Daily cost per job and per landed job per provider: v_cost_day, v_landed_cost_day, v_plan_cost_day (derived from jobs, lands and lane_hist; no rows copied)."""
    _all_views(con)

def _m27(con, T=None):
    """Rebuild v_coverage now that codex reports usage; existing databases keep the old view until this migration."""
    con.execute("DROP VIEW IF EXISTS v_coverage"); con.execute(next(s for s in _views() if s.startswith("CREATE VIEW v_coverage ")))

def _m28(con, T=None):
    """Rebuild v_landed_cost_day so duplicate and no-change lands rows do not count as landed cost on upgraded databases."""
    con.execute("DROP VIEW IF EXISTS v_landed_cost_day")
    con.execute("""CREATE VIEW v_landed_cost_day AS SELECT day, provider_key, count(*) landed_jobs, round(sum(cost_usd), 6) cost_usd,
        round(sum(list_usd), 6) list_usd, sum(tokens) tokens, round(sum(cost_usd) / nullif(count(*), 0), 6) cost_per_landed
      FROM v_landed_cost WHERE job_row_id IN (SELECT job_row_id FROM lands WHERE job_row_id IS NOT NULL AND outcome IS NULL)
      GROUP BY day, provider_key""")

def _m29(con, T=None):
    """Add command_usage: daily totals per command verb and duty step, with no arguments, paths or names kept."""
    con.execute("CREATE TABLE IF NOT EXISTS command_usage (day TEXT, kind TEXT, verb TEXT, runs INTEGER NOT NULL DEFAULT 0, "
                "seconds REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, kind, verb))")

def _m30(con, T=None):
    """Add jobs.git_repo: repository name of a job's cwd recorded at start; NULL on old rows."""
    _add_cols(con, "jobs", dict(git_repo="TEXT"))


def _m31(con, T=None):
    """Add and backfill jobs.ask_id, the canonical ASKS row a job belongs to; indexed for swarm trace."""
    _add_cols(con, "jobs", dict(ask_id="TEXT"))
    con.execute("CREATE INDEX IF NOT EXISTS jobs_ask ON jobs(ask_id)")
    if not T or "ask_id_of" not in T: return
    root, text_at = T["ROOT"], T["brief_text_at"]
    for rid, job in con.execute("SELECT id, job FROM jobs WHERE ask_id IS NULL AND job NOT LIKE 'rv%'").fetchall():
        base = T["_base"](job)
        text = text_at(root, job) or (text_at(root, base) if base != job else "")
        aid = T["ask_id_of"](job, text) or (T["ask_id_of"](base, text) if base != job else "")
        if aid: con.execute("UPDATE jobs SET ask_id=? WHERE id=?", (aid, rid))
    cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    brief_sql = " OR brief_id IN (?,?)" if "brief_id" in cols else ""
    order = "ended DESC, rowid DESC" if "ended" in cols else "rowid DESC"
    for rid, job in con.execute("SELECT id, job FROM jobs WHERE ask_id IS NULL AND job LIKE 'rv%'").fetchall():
        target = T["_rv_base"](job)
        if not target: continue
        target_base = CHAIN.sub("", target)
        args = (target, target_base, target, target_base) if brief_sql else (target, target_base)
        row = con.execute(f"""SELECT ask_id FROM jobs WHERE ask_id IS NOT NULL AND ask_id<>'' AND (job IN (?,?){brief_sql})
            ORDER BY {order} LIMIT 1""", args).fetchone()
        if row: con.execute("UPDATE jobs SET ask_id=? WHERE id=?", (row[0], rid))

def _m32(con, T=None):
    """Rewrite meter stamps outside %Y-%m-%dT%H:%MZ (such as ISO +00:00Z) to the UTC minute; a key collision merges non-null readings and removes the duplicate."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meter'").fetchone(): return
    rows = con.execute("SELECT rowid, ts, lane, window, used_frac, remaining, spend FROM meter " \
        "WHERE ts IS NOT NULL AND ts NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]Z'").fetchall()
    for rid, ts, lane, window, used, remaining, spend in rows:
        s = str(ts).strip()
        try:
            x = dt.datetime.fromisoformat(s[:-1] if s.endswith("Z") else s)
        except ValueError:
            continue
        if x.tzinfo is None: x = x.replace(tzinfo=dt.timezone.utc)
        new = x.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        if new == ts: continue
        hit = con.execute("SELECT rowid FROM meter WHERE ts=? AND lane=? AND window=?", (new, lane, window)).fetchone()
        if hit is None:
            con.execute("UPDATE meter SET ts=? WHERE rowid=?", (new, rid))
        else:
            con.execute("UPDATE meter SET used_frac=coalesce(?,used_frac), remaining=coalesce(?,remaining), spend=coalesce(?,spend) WHERE rowid=?",
                        (used, remaining, spend, hit[0]))
            con.execute("DELETE FROM meter WHERE rowid=?", (rid,))

def _m33(con, T=None):
    """Add jobs.routing_version (sha256 of the live routing config at job start) and jobs.prompt_version (frame name and sha256 of its text; NULL on old rows)."""
    _add_cols(con, "jobs", dict(routing_version="TEXT", prompt_version="TEXT"))

def _m34(con, T=None):
    """Stage stamps (ASKS trace slices): first edit, tests start/end and the build->review link on jobs; the deploy/live time on lands. NULL = no evidence."""
    _add_cols(con, "jobs", dict(first_edit_ts="TEXT", tests_started="TEXT", tests_ended="TEXT", review_job_id="TEXT"))
    _add_cols(con, "lands", dict(live_ts="TEXT"))

def _m35(con, T=None):
    """After-landing outcomes (ASKS trace slice b) on lands: reverting commit sha, later landed repair brief and time, first later job re-asking the same ask. NULL = no evidence."""
    _add_cols(con, "lands", dict(reverted_sha="TEXT", repaired_brief="TEXT", repaired_ts="TEXT", asked_again_ts="TEXT"))

def _m36(con, T=None):
    """Waste slice (ASKS 1228): jobs.drop_reason (the latest dropped.tsv disposition of the job's branch; NULL = not dropped) and the daily waste view."""
    _add_cols(con, "jobs", dict(drop_reason="TEXT"))
    con.execute(WASTE_VIEW)

def _m37(con, T=None):
    """Waste fix (ASKS 1085 item 5): a succeeded review/scan/plan that was not dropped or duplicate delivered its result without landing, so v_waste_day no longer counts it as unknown."""
    con.execute("DROP VIEW IF EXISTS v_waste_day")
    con.execute(WASTE_VIEW)

def _m38(con, T=None):
    """clear lands.repaired_brief/repaired_ts filled by the old same-ask-or-brief rule (normal follow-up work counted as a repair); the next after-landing fill refills them under the narrowed rule (fix of the same brief, merge-sha naming, or reverted). asked_again_ts is untouched."""
    have = {r[1] for r in con.execute("PRAGMA table_info(lands)")}
    if {"repaired_brief", "repaired_ts"} <= have:
        con.execute("UPDATE lands SET repaired_brief=NULL, repaired_ts=NULL WHERE repaired_brief IS NOT NULL OR repaired_ts IS NOT NULL")

def _m39(con, T=None):
    """v_box_group covers every box provider (box, agent37, devin and configured own providers), not only rows with a group id and setup time; it adds covered_jobs and coverage_pct so setup/token figures say how much of the box population they rest on."""
    con.execute("DROP VIEW IF EXISTS v_box_group"); con.execute(next(s for s in _views() if s.startswith("CREATE VIEW v_box_group ")))

def _m40(con, T=None):
    """Restart interruptions are restart_stopped/stopped_requeued in current telemetry; rebuild lane-quality views so every restart spelling leaves success denominators."""
    for name in ("lane_day", "lane_model_day", "lane_hour", "settings_summary", "v_attempts", "v_attempts_all"):
        con.execute(f"DROP VIEW IF EXISTS {name}")
    con.execute(VIEW); con.execute(MODEL_DAY_VIEW); con.execute(HOUR_VIEW); con.execute(SETTINGS_VIEW)
    con.execute(f"CREATE VIEW v_attempts_all AS {V_ATTEMPTS_ALL}")
    con.execute(f"CREATE VIEW v_attempts AS SELECT w.win, a.* FROM v_attempts_all a JOIN {_WIN} w ON a.ended>=w.cut")

def _m41(con, T=None):
    """jobs.write_tps (output+reasoning tokens over text/reasoning part time, messages with no tool call) and jobs.ttft_s (wait to the first text/reasoning part); v_attempts_all carries both."""
    _add_cols(con, "jobs", dict(write_tps="REAL", ttft_s="REAL"))
    _m40(con, T)

MIGRATIONS = [_m1, _m2, _m3, _m4, _m5, _m6, _m7, _m8, _m9, _m10, _m11, _m12, _m13, _m14, _m15, _m16, _m17, _m18, _m19, _m20, _m21, _m22, _m23, _m24, _m25, _m26, _m27, _m28, _m29, _m30, _m31, _m32, _m33, _m34, _m35, _m36, _m37, _m38, _m39, _m40, _m41]


def _init_task_schema(con):
    """Best-effort: add the unified task tables in the same db (never touches existing tables/rows; failures are swallowed)."""
    try:
        from swarm.core import task
        task.init_schema(con); con.commit()
    except Exception as exc: logging.getLogger(__name__).debug("task schema init failed: %s", type(exc).__name__)

def migrate(con, path=None, T=None):
    """Bring the db to the newest user_version; False when the write lock cannot be had. path is backed up first."""
    version = lambda: con.execute("PRAGMA user_version").fetchone()[0]
    if version() >= len(MIGRATIONS): _init_task_schema(con); return True
    if path and con.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
        path = pathlib.Path(path); final = path.with_name(f"{path.name}.v{len(MIGRATIONS)}.bak"); tmp = final.with_name(f"{final.name}.{os.getpid()}.tmp")
        src, dst = sqlite3.connect(f"file:{path}?mode=ro", uri=True), sqlite3.connect(tmp)
        try:
            src.backup(dst)
            try: os.link(tmp, final)   # never overwrites: a late second migrator keeps the pre-migration copy
            except FileExistsError: pass
        finally: src.close(); dst.close(); tmp.unlink(missing_ok=True)
    old, con.isolation_level = con.isolation_level, None
    try:
        try: con.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError: return False
        try:
            for i in range(version(), len(MIGRATIONS)): MIGRATIONS[i](con, T); con.execute(f"PRAGMA user_version={i + 1}")
            con.execute("COMMIT")
        except BaseException: con.execute("ROLLBACK"); raise
    finally: con.isolation_level = old
    _init_task_schema(con)
    return True
