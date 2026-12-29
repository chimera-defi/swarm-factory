# Agents not needing tokens — plan and 7-day measure (ASKS 828)

Moved from the operator's 12-22 plan (`../SWARM_UPGRADES_1222.md`, section "Run the swarm on code, not agent turns", operator 12-22 ~22:12 -03). Earlier repo copies: `reports/TOKEN_PLAN_1226.md`, `reports/SWARM_PLAN_828.md`.

**Rule:** code does anything with a checkable answer; a model is called only for judgment; a Claude session only for a failed check or a decision.

## The plan, as moved

1. **Landing:** rebase, test, merge in code; a model job only for a real conflict or failing test.
2. **Wake-ups:** code handles routine events and batches the rest; cheap desk session in front.
3. **Lane sizes:** one allocator owns the 30 slots; dry run first.
4. **Grooming:** dedupe, batching, superseded drops in code.
5. **Retries:** quota and crash jobs resume with their commits.
6. **Status:** one command prints the operator summary (lands, backlog, tokens per land, lanes, what failed), so no session digs for it; reuse `swarm pulse`.
7. **Track daily:** Claude turns and tokens on swarm sessions, tokens per landed job, unmerged count. Each item must move one of them or be reverted.

Implemented on main: landing path (`6710b8ce7`, `a7399b4fb`), wake-ups (`a54f91dd8`, `f729ae89a`, `4b8de8755`), allocator (`cb3896e8a`, merged `8015ddcf4`, `rebalance.live=true`), grooming (`e52b03ab8`, `e96477138`), retries (`308f6551e`, merged `59fb32864`), pulse/scorecard (`8b037abf1`, `957ad9ada`; `reports.daily_rows`), and per-brief Claude attribution (`reports.claude_brief_rows`, 12-29). Not complete: batching trial scoring/winner default and the Fireworks Flex/Spot tier move.

## 7-day measure (12-23..12-29; baseline 12-22)

Claude side re-derived from session JSONLs under `~/.claude/projects` (`telemetry_parse.claude_usage(days=13)`), landed = `reports.daily_rows(root=..., days=12)` north-star landed briefs (landed within 6h). Fresh = input+output, excluding cache; incl-cache adds cache read+write. Full table/commands in `reports/MEASURE_828_830_915_1229.md`.

| day | landed | Claude msgs | turns/landed | Claude fresh tok/landed | Claude incl-cache tok/landed | cost/landed | token cov |
|---|---:|---:|---:|---:|---:|---:|---:|
| 12-22 baseline | 558 | 17045 | 30.5 | 23.2k | 3.71M | $1.90 | 89.8% |
| 12-23 | 381 | 16605 | 43.6 | 36.6k | 5.13M | $3.01 | 89.8% |
| 12-24 | 232 | 20029 | 86.3 | 88.9k | 9.64M | $6.40 | 80.2% |
| 12-25 | 605 | 22296 | 36.9 | 33.1k | 4.22M | $2.54 | 86.1% |
| 12-26 | 852 | 23347 | 27.4 | 25.1k | 3.16M | $1.90 | 76.6% * |
| 12-27 | 578 | 16644 | 28.8 | 22.9k | 3.41M | $2.02 | 81.0% |
| 12-28 | 682 | 10953 | 16.1 | 11.2k | 1.88M | $1.02 | 92.1% |
| 12-29 partial | 285 | 8260 | 29.0 | 22.4k | 3.35M | $1.86 | 91.2% |

\* 12-26 token coverage 76.6% is under the 80% comparability floor. 12-29 is a partial UTC day at 15:11Z. Since 12-26 turns/landed and Claude tokens/landed are below the 12-22 baseline; 12-23..25 ran higher. Job-telemetry fresh tokens/landed (not Claude-only) fell from 1.09M on 12-22 to 259k on 12-25, 208k on 12-26, 245k on 12-27, 236k on 12-28 and 441k on partial 12-29; the older 398k baseline figure came from a different rolling scorecard window and is not reproduced by current `daily_rows`.

## Per-brief Claude attribution (12-29)

The day-level ratio above could not say which landed brief spent the turns. `reports.claude_brief_rows(root=..., days=N)` now matches each landed brief's own job windows and ids to transcript records with the same attribution ingest uses (`telemetry_parse.claude_job_records`), so `turns_per_landed`, `fresh_in_per_landed` and `claude_coverage_pct` are per brief. A brief with no matching transcript counts as landed but not in the Claude numerator; missing usage stays missing. Re-derive on the operator host:

```sh
PYTHONPATH=src python3 - <<'PY'
import datetime as dt
from swarm.addons import reports as R
from swarm.core import telemetry as T
rows = R.claude_brief_rows(root='.', days=8, tele=T)
for r in rows: print(r["day"], r["briefs_landed"], r["claude_msgs"], r["turns_per_landed"], r["fresh_in_per_landed"], r["claude_coverage_pct"])
PY
```

Proof: `uv run --frozen python -m pytest tests/test_claude_brief_rows.py -q -p no:cacheprovider` (2 passed). The test covers message-id dedupe and the landed-without-transcript case; it does not run against the live transcript store (not present off the operator host).

## What still needs agents

- **Judgment and reviews:** substantive code review verdicts, design choices, ambiguous specs, and picking what to build next.
- **Real failures:** resolving a genuine merge conflict or a failing test that code could not fix, and incident RCA when a check fails.
- **Host/live-only work:** private files, live ledgers/config, verification that needs the operator host.
- **Operator dialogue:** status questions, priorities, and decisions code cannot infer.
- **Not yet automated:** batching-arm scoring/winner selection and the Fireworks Flex/Spot tier move.
