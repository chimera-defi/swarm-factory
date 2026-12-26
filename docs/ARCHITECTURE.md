# Architecture
How the swarm is built, module by module, today and after the re-architecture. Updated in the same merge as each stage. `tests/test_architecture.py` reads the tables below: a module without a row, an import a row does not allow, or a file over its budget fails the test.

## In one minute
A **brief** (a text file with a short header) enters the **queue**. The **allocator** decides how many jobs each lane may run. The **runner** gives a brief to a lane, and the worker runs it with one provider, on this host or in a box. The result is a branch, a structured JSON receipt, and a row in the unified SQLite database (`telemetry.db` WAL, mirrored to `STATUS.tsv`). **Landing** tests, requests an async review, re-tests if a reviewer committed, merges `--no-ff`, and archives the branch and its copies. **Reports** only read `telemetry.db` (`mode=ro`). The **scheduler** builds the 15-minute sweep line and insights for ops_loop. `cli.py` is the composition root that wires boxes and add-ons into core.

<picture><source media="(prefers-color-scheme: dark)" srcset="images/architecture-dark.png"><img alt="Architecture: cli.py wires three groups together: the core modules (paths, config, brief and history, the task database, slot allocation, landing, notices and scheduling), the plug-in box providers, and the add-ons for reports and operator duties, which are off by default." src="images/architecture-light.png" width="440"></picture>

## Today, measured on 23 December
| fact | today | aim | falls in stage |
|---|---|---|---|
| modules in one import cycle (each reaches all the others) | 32 of 55 | 0 | 2 to 8 |
| files that name STATUS.tsv | 24 | 1 | 2 |
| files that name landed.txt | 20 | 1 | 3 |
| files that name routing.json | 28 | 1 | 4 |
| files that name telemetry.db | 19 | 1 | 7 |
| largest file | 4,873 lines | 900 | 5, 8 |

The first five numbers can only fall: the test holds each one at its last value.

## Rules
1. The CLI imports add-ons, core and the sole adapter, `adapters/probe.py`. The probe imports core config, secrets and paths. Core imports neither adapters nor add-ons.
2. An import inside a function counts like any other. It is not a way around rule 1.
3. One owner for each kind of state. Other modules ask the owner; they never open the file.
4. No provider name, home path, session name or limit in core. Those are config: an installation's own names and paths are the `site` block (`config.site(key)`).
5. A module does one job. When it needs "and" to describe it, split it.
6. A stage moves one owner, points every caller at it and deletes the old code in the same merge.

## Who owns which state
| state | owner | everyone else |
|---|---|---|
| briefs: queue/, taken/, done/, held/ | core/queue.py | `queue.add, take, complete, requeue, drop, list` |
| STATUS.tsv | core/history.py | `history.append, rows, last, outcome` |
| brief header format | core/brief.py | `brief.parse, render, problems, repair` |
| landed.txt, LAND_READY.tsv, train.json, rebase.json, swarm refs | core/landing/ | `landing.candidates, proof, submit` |
| lane caps in the config file | core/allocator.py | `allocator.caps` |
| the config file itself | core/config.py | `config.load, save` |
| keys | core/secrets.py | `secrets.get(ref)`, never printed; `scrub(text)` strips them |
| telemetry.db | core/telemetry.py | `record` to write, `query` to read |
| messages to sessions, the bus and the operator | core/notify.py | `notify.send` |
| releases/, current | core/release.py | `swarm deploy` |

## Target package
Code lives in `src/swarm/` (the root already holds the `swarm` command, so the package cannot sit beside it). Budgets are upper bounds in lines. A budget is a warning to split, not a reason to drop a safety behaviour.

| module | one responsibility | public interface | may import | budget |
|---|---|---|---|---|
| core/flat.py | forwards an old flat module's attributes to the package modules that own them now; registered copies resolve state through their module, unregistered copies use their own globals | `forward(flat, *owners, ctx=())` | - | 90 |
| core/paths.py | where state and code are | `ROOT, CODE, tool(name), job_config_home()` | - | 70 |
| core/mirror.py | public mirror status line from mirror.json | `line(root)` | - | 60 |
| core/config.py | read, check and save the one config file | `load(), save(change), lane(id), repo(name)` | core/paths | 733 |
| core/secrets.py | turn `env:` and `file:` references into keys; remove keys from text | `get(ref), scrub(text)` | core/paths | 140 |
| swarm/__init__.py | package root: what `swarm.*` imports | - | - | 30 |
| core/__init__.py | package root of core | - | - | 30 |
| core/state.py | brief format and job history | `parse_brief(), append(), rows(), last(id)` | core/paths, core/config, core/secrets, core/task | 826 |
| core/brief.py | canonical brief parser, checker and repair, and the brief write-file list | `parse(), render(), problems(), repair(), body_write_files(), review_sha()` | core/config | 527 |
| core/receipt.py | structured JSON job receipt writer | `Receipt, write_receipt(), receipt_path()` | - | 200 |
| core/causes.py | single canonical failure cause classifier | `classify_error()` | - | 350 |
| core/task.py | task and state rows in SQLite (telemetry.db WAL): tasks, attempts, messages | `open_task, set_step, land_task, archive_task, record_attempt, record_message, close_gone, get_task, find_tasks, init_schema` | - | 500 |
| core/telemetry.py | event store and its read-only views; one SQLite file, telemetry.db in WAL mode, holds task/attempt/message, never a second db | `record(event), query(view), ingest(), ingest_host()` | core/paths, core/config, core/secrets, core/state, core/brief, core/history, core/quota, core/task, core/telemetry_parse, core/telemetry_views, core/telemetry_schema, core/telemetry_boxes, core/telemetry_host, core/telemetry_export, core/telemetry_ingest, core/flat, core/landing/proof, core/landing/restack, core/landing/review, core/landing/state | 1440 |
| core/telemetry_parse.py | text and log parsing outside the database: Claude session/stream records and costs, box log lines, receipts and failure classification | `claude_usage, claude_stream_totals, box_line, box_tokens, box_res, hamster_line, devin_usage, tool_log_vals, usage_note, media_receipt, settings_of, subq_log, clean_lines, last_error, classify` | core/causes, core/paths, core/secrets | 660 |
| core/telemetry_views.py | read-only telemetry.db scorecard and digest views: lane/provider/model rollups, failure and results splits | `coverage_alarms, results_split, lane_rows, lane_times_outcome, failure_rows, model_provider_rows` | core/config, core/telemetry_parse | 380 |
| core/telemetry_schema.py | telemetry.db tables, view SQL and the user_version migration chain; migrations run against the caller's flat globals `T` (path and tree operations included) | `SCHEMA, MIGRATIONS, migrate` | core/config, core/task, core/telemetry_views | 440 |
| core/telemetry_boxes.py | Agent37 busy-vs-billed time: box create/delete events, recorded box jobs and daily spend; box provider/id fill including hamster lanes; caller state comes from `_T` | `a37_busy_billed, a37_busy_billed_rows, box_fill, hamster_fill` | - | 200 |
| core/telemetry_host.py | read-only Hetzner sar/sysstat history into host_meter (load, cpu, memory, disk, job slot use); caller holds the connection | `parse_sar, slots_at, ingest` | core/config | 120 |
| core/telemetry_export.py | public JSON export: provider/model/thinking/fast/boost detail plus one roll-up per provider, no ids or paths; caller state comes from `_T` | `export` | core/telemetry_parse, core/telemetry_schema, core/telemetry_views | 240 |
| core/telemetry_ingest.py | read finished jobs into rows from STATUS events, opencode sessions, tool and box logs, plus historical backfill, root-aware parse/schema calls and the token-usage study rollup | `ingest, ingest_failures, outcome, insert_job, backfill, rollup_day, status_events, submitter, success_of, status_success, status_nochange` | core/history, core/telemetry_parse, core/telemetry_schema, core/telemetry_views, core/config | 867 |
| core/privacy.py | what a brief may be shown to | `scan(brief), allowed(brief, lane)` | core/config, core/secrets, core/state, core/brief | 270 |
| core/derived.py | the job a brief derives from, for privacy inheritance | `source_ids, mark_derived, private_reason` | core/brief, core/privacy | 220 |
| core/queue.py | every change to a brief's place, plus the repo/privacy key used for compatible box groups | `add, take, complete, requeue, drop, list, cancel, id_holder, review_id_collision` | core/brief, core/paths, core/config, core/state, core/privacy, core/history, core/task, core/landing/proof, core/landing/state | 1040 |
| core/refill.py | read-only check briefs from open ASKS rows, and requeue of dropped jobs, when the queue is low or slots idle; a load-held queue is not empty | `run` | core/queue, core/config | 190 |
| core/supply.py | module passes queued while a paid plan is under half its month | `supply, supply_repo, supply_lanes, vendored, marked` | core/config, core/queue | 183 |
| core/campaign.py | jobs grouped by `campaign:`: report, landing plan, reconcile | `report, plan, reconcile` | core/paths, core/queue | 460 |
| core/notify.py | one filter and one digest for every outgoing message | `notify_once` | core/paths, core/config, core/secrets, core/state, core/task, core/history, core/brief, core/notify_batch, core/landing/state | 951 |
| core/notify_batch.py | which finished-job notices wait and go out together per asker | `quiet, add, flush` | - | 80 |
| core/history.py | canonical STATUS.tsv reader/writer with mtime cache | `parse_line(), rows(), last(id), append(), outcome(row), review_verdict_shas()` | core/paths, core/config, core/secrets, core/state, core/brief, core/landing/state | 900 |
| core/groom.py | queue groom: drop dead briefs, dedupe, batch and park queued ones | `groom, groom_conf` | core/brief, core/config, core/history, core/paths, core/landing/proof, core/landing/restack, core/landing/state, core/landing/batch | 780 |
| core/requeue.py | terminal rows against the landed ledger: rebuild a lost brief and queue one continuation | `scan, requeue_needs, repo_candidates` | core/history, core/queue, core/successors, core/config | 654 |
| core/successors.py | which job ids name the same work as an earlier one | `successor_job, sandbox_series` | core/queue | 110 |
| core/dropped.py | class every dropped.tsv row for `swarm drops` and the lost-work duty | `classify_dropped, render_dropped, build_redo` | core/requeue | 490 |
| core/rules.py | shared mapping lookup helpers used by the slot allocator | `_val, _u` | - | 80 |
| core/allocator.py | slots per lane inside the fixed total | `allocate, caps, rebalance` | core/config, core/state, core/queue, core/rules | 800 |
| core/quota.py | plan quota windows, reset math, and meter readings | `quota_windows, quota_target, next_window_reset, go_meter` | core/paths, core/config | 650 |
| core/pools.py | quota, pool and start rules for the runner, owning its shared state | `configure, pool_yield, used_up, eff_cap, meter_frac, go_ok` | core/quota, core/config | 871 |
| core/execute.py | a job's finish in git and its closing: receipts, WIP continuation, restarts, recovery, stop hooks | `configure, activity, receipt, save_wip, restart_row, stop_job, on_term, recover_taken, close_job` | core/paths, core/brief, core/causes, core/history, core/pools, core/receipt, core/task, core/telemetry_parse, core/config, core/landing/archive | 500 |
| core/jobproc.py | one job's process tree and systemd scope: resource sampling, OOM, start | `ResSampler, tree_stats, scope_name, scope_oom, job_popen` | - | 100 |
| core/worker.py | one job's execution and the lane worker loop: sessions, media, prompt framing, host and box runs, receipts, closing | `configure, session_receipt, run_session, media_step, run, worker, _emit_receipt` | core/config, core/execute, core/paths, core/pools, core/receipt, core/causes, core/telemetry_parse, core/jobproc, core/brief, core/prompt, core/clean, core/landing/state | 1119 |
| core/reviews.py | which reviews run: one review per change (two if the config asks; leak/export/money diffs get an adversarial second review), and the checks that keep it that way | `configure, review_exists, skip_reason, queue_tested_reviews` | core/brief, core/history, core/derived, core/prompt, core/config | 638 |
| core/gates.py | is an ok job's output good enough, and did a build job really change nothing | `configure, output_gate, accept, requeue_once, build_noop` | core/history, core/reviews, core/telemetry_parse | 500 |
| core/prompt.py | the text a job is given | `build(brief, lane)` | core/paths, core/config, core/state | 900 |
| core/claim.py | queue choice: normalize, park, take, and the block reasons show reports | `configure, take, queued_block, blocked_detail, overlapping_taken` | core/brief, core/config, core/pools, core/history, core/landing/state, core/derived | 650 |
| core/worktree.py | one job's checkout: make, save, clean | `configure, worktree, prior_branch, review_rebase, stray_marker` | core/pools, core/landing/state | 630 |
| core/clean.py | removing merged/clean worktrees, scratch files, and old out logs | `tidy, tidy_reap, tidy_repos` | core/paths, core/config, core/state, core/history, core/tmp_scan | 871 |
| core/tmp_scan.py | inspect temporary entries and open paths for tidy | `open_paths, inspect_entry` | - | 100 |
| core/runner.py | the queue runner (`swarm run`): start, watch and finish jobs; the helpers still at the top of the repository arrive through `wire()` | `wire(), main()` | core/brief, core/flat, core/config, core/quota, core/privacy, core/history, core/prompt, core/release, core/pools, core/reviews, core/gates, core/claim, core/worktree, core/execute, core/worker, boxes/pins, boxes/offload, boxes/group, core/jobproc | 200 |
| core/landing/__init__.py | package root of landing | `archive_branch, is_blocked_undo, load_undo_blocklist, sibling_branches` | core/landing/state | 30 |
| core/landing/state.py | git reads, undo blocklist, non-destructive archival, sibling closure, brief-requested files | `load_undo_blocklist, is_blocked_undo, archive_branch, sibling_branches, requested_files, input_file_warnings` | core/brief | 500 |
| core/landing/proof.py | is this work on main | `landed(repo, ref), record()` | core/paths, core/config, core/state, core/history, core/landing/state | 900 |
| core/landing/ready.py | which branches may land, and why not | `candidates(repo)` | core/paths, core/config, core/state, core/history, core/queue, core/brief, core/landing/state, core/landing/review, core/landing/proof, core/landing/restack, core/landing/reject, core/telemetry_parse, core/reviews | 720 |
| core/landing/restack.py | move a branch onto a new base, in code | `restack(repo, branch)` | core/paths, core/config, core/state, core/landing/state, core/landing/proof | 540 |
| core/landing/batch.py | group queued briefs, fold or publish the batch, undo it | `chunks, rv_chunks, overlap_parts, rbb_text, unmerge` | core/brief, core/history, core/paths, core/landing/state | 400 |
| core/landing/review.py | verdict parsing | `parse_verdict, review_outcome` | core/telemetry_parse | 350 |
| core/landing/train.py | the one landing pass: gather, order, pick, resolve state, stale base, bring up to date, test, review state, merge, tidy | `run_pass, Pass` | core/paths, core/history, core/task, core/landing/proof, core/landing/ready, core/landing/restack, core/landing/state, core/landing/branch, core/landing/testrun, core/landing/resolve, core/landing/reject | 769 |
| core/landing/branch.py | the pass's view of one repo: git and ledger helpers, holds, undo list, merge gates, train worktree, status line | `status_line, _tree_gate, _append_landed` | core/paths, core/history, core/config, core/landing/state, core/landing/proof, core/landing/ready, core/landing/restack, core/landing/resolve, core/landing/testrun | 500 |
| core/landing/archive.py | close a branch and its copies after landing or drop, and audit the landed ledger (`swarm landed-verify`) | `close(repo, branch, why), scan, render` | core/paths, core/brief, core/config, core/state, core/history, core/task, core/queue, core/landing/state, core/landing/proof, core/landing/restack, core/derived, core/telemetry, core/landing/ready | 925 |
| core/landing/testrun.py | pick a test command for a branch, run it on the host or in an Agent37 box, batch ready branches into one stack, and keep the tested rows current | `_run_tests, _batch_green, _tests_for, _refresh_tested` | core/paths, core/history, core/landing/proof, core/landing/ready, core/landing/restack, core/landing/resolve, core/landing/state, boxes/agent37, boxes/job, core/landing/testcmd, core/pools | 257 |
| core/landing/testcmd.py | pick the test command for a branch | `_tests_for, _uv_pytest` | core/landing/resolve | 60 |
| core/landing/reject.py | rejected work the lander must never pick up again: PR closed unmerged, reverted merge, rejected drop, or the same content renamed | `rejected(root, repo, branch)` | core/history, core/paths, core/landing/proof, core/landing/state, core/landing/restack | 210 |
| core/landing/resolve.py | merge-train conflicts and resolver briefs: merge-tree probes, the commands a resolver runs, the briefs and the resolver lifecycle | `_merge_tree, _how, _queue_resolve, _resolver_live, _take_review_commits` | core/history, core/paths, core/landing/proof, core/landing/ready, core/landing/state, core/config, core/derived | 335 |
| core/release.py | build, check and switch releases | `deploy(sha), back()` | core/paths | 220 |
| core/scheduler.py | sweep line, insights and batching for ops_loop | `sweep_line, insights` | core/paths, core/config, core/derived | 400 |
| boxes/__init__.py | package root of sandbox box providers | - | - | 30 |
| boxes/base.py | shared HTTP and command reply helpers | `http, box_reply, reply_size, size_reply` | - | 80 |
| boxes/agent37.py | Agent37 API client and box provider: pacing, retries, create, upload, exec, fetch, delete, cost, sweep, warm pool | `create, upload, exec, fetch, delete, cost, sweep, _pool_take, release, _pool_drain, _pool_purge, watch` | boxes/base, core/config, core/paths | 820 |
| boxes/hamster.py | Hamster (tryhamster/Chief) MCP client and delivery-sandbox handling | `call, ask, sandbox, files, apply, main` | boxes/base, core/config, core/landing/state | 440 |
| boxes/devin.py | Devin cloud sandbox commands and file transfers | `drs, pick, put, get` | boxes/base | 200 |
| boxes/job.py | run any box job: snapshots and bundles, prepare, run_job/run_group and the branches a box returns, and the box's own commit message | `prepare, run_job, run_group, park_refs, adopt_own, drop_own, promote_refs` | boxes/devin, boxes/agent37, boxes/shared, core/landing/restack, core/secrets | 630 |
| boxes/shared.py | shared per-project box inputs: resolve and refuse unsafe inputs, snapshot once per group and restore pristine before each member | `project_shared_inputs, check_shared_inputs, _shared_snapshot, _restore_shared_cmd, stage_shared_inputs, _project_top` | boxes/pins, core/pools, core/privacy | 140 |
| boxes/group.py | compatible queued briefs sharing one prepared box, with a separate worktree, run, patch and completion for each | `group_claim, group_open, group_finish` | core/brief, core/pools, core/queue, core/execute | 260 |
| boxes/mirror.py | what the SSH box holds at this host's paths (manifest read from the box), the job's own-tree link and the tick's change-triggered mirror sync | `lane_may, manifest, holds, unchanged, refs_cover, prelude, entries, sync_signature, sync_needed, sync_record, sync_recent, sync_lock, tick_sync` | core/pools | 200 |
| boxes/pins.py | which briefs may run off this host: host-only names in a brief, the files and done reports a box may be sent, and why a pin stays | `configure, host_need, output_outside, host_file_brief, live_file_named, named_paths, read_only_job, box_ships_file, box_ships_report, done_reports_named, box_report, box_brief, write_ok, write_targets` | boxes/mirror, core/brief | 229 |
| boxes/outputs.py | box error scrubbing, returned archive checks and home file write-back | `scrub_box_error, _tar_has_secret, land_writes` | core/secrets | 51 |
| boxes/offload.py | host load and box choice, box slots, report shipping, sandbox job path, grouped box dispatch, taking over box jobs after a restart, offload and the Agent37 sweeper | `configure, attach_boxes, reattach_boxes, box_record, host_reserved, host_slot, host_wait, host_busy, a37_only, offload_why, box_guards, box_take, devin_ok, sandbox_once, sandbox_run, offload, stream_error, keep_box_log, ship_done_reports, hamster_failure_reason, a37_watch, a37_sweeper` | boxes/outputs, boxes/pins, boxes/mirror, boxes/agent37, boxes/devin, boxes/job, core/brief, core/history, core/pools, core/config, core/execute, core/secrets | 917 |
| adapters/base.py | what every provider must offer | `run, classify, meter, cost, guard` | core/config | 270 |
| adapters/command.py | lanes that run a command line tool with a model | base | adapters/base, core/config, core/secrets, core/paths | 720 |
| adapters/anthropic.py | direct Anthropic API lanes | base | adapters/base, core/config, core/secrets, core/paths | 220 |
| adapters/devin.py | Devin sessions | base | adapters/base, core/config, core/secrets, core/paths | 450 |
| adapters/box.py | run any lane's job in a sandbox and bring the branch back | `open, run, fetch, close` | adapters/base, core/config, core/secrets, core/paths | 1260 |
| adapters/hamster.py | Hamster sandboxes | base | adapters/base, core/config, core/secrets, core/paths | 450 |
| adapters/probe.py | quota readings, the Fireworks dashboard meter and the FlyRouter spend guard | `read(lane), fw_meter, flyrouter_guard` | adapters/base, core/config, core/secrets, core/paths | 685 |
| addons/__init__.py | package root of add-ons | - | - | 30 |
| addons/reports.py | shared report helpers, the provider verdict, the daily scorecard and the routing blocks in the docs | `run, value_rows, daily_rows, render_doc` | core/config, core/state, core/telemetry, addons/rework | 900 |
| addons/rework.py | the git-history rework walk behind swarm stats: one history read and one file read per repo, landed shas classed kept, fixed later or reverted | `rework_counts` | core/config, - | 120 |
| addons/pulse.py | the one-screen swarm picture, with the done-but-not-landed count and box provider table | `collect, render, measure_bottlenecks, per_repo_line, landing_holds, box_table, box_table_lines` | addons/reports, addons/unlanded, addons/weekly, core/config, core/history, core/release, core/landing/proof, core/landing/state, core/landing/restack | 540 |
| addons/unlanded.py | the done-but-not-landed count and the `swarm unlanded` rows, including reviewer branches holding unmerged code | `done_unlanded, done_unlanded_line, unlanded_rows, render, print_rows` | addons/reports, core/brief, core/config, core/history, core/state, core/telemetry, core/landing/archive, core/landing/proof, core/landing/ready, core/landing/review, core/landing/state | 220 |
| addons/weekly.py | the weekly 'is the swarm getting better' read behind one pulse line: this 7 d against the previous 7 d, telemetry only | `weekly_trend, weekly_line` | - | 60 |
| addons/scorecard.py | LANES, SPEED_SETTINGS and SETTINGS TSVs and STATS.json/md | `run, write_stats` | addons/reports, addons/pulse | 260 |
| addons/tokens.py | token and quota report (`swarm tokens`) and the opencode tokens/s table | `main, run_summary` | addons/reports, core/config, core/state, core/telemetry, core/telemetry_parse | 460 |
| addons/views.py | what the `swarm` read verbs print: job lists, one job, the telemetry views | `job_list, job_show, stats_view, coverage_warnings` | core/brief, core/history, core/prompt, addons/reports, addons/stats_calc, core/notify | 409 |
| addons/stats_calc.py | the seeded bootstrap confidence ranges behind swarm stats, drawn with the standard library's samplers | `_bootstrap_share, _bootstrap_mean, _bootstrap_diff` | - | 60 |
| addons/bench.py | the daily per-lane bench readback from the telemetry views: lane_day rows inside the window only, then per-lane charts over the same windowed rows; `bench_write` and `study_write` write out/LANE_BENCH.md, LANE_BENCH.tsv and TOKEN_STUDY.md (the ops tick's `lane_bench` duty, once per UTC day, and `swarm bench --out DIR`) | `bench_rows, bench_charts, bench_view, bench_write, study_write` | addons/reports | 110 |
| addons/operator.py | duties for one operator's host and ledgers, and provider balance reads (`swarm costbench`); off by default | duties, `read_providers, runway_warnings` | core/config, core/state, core/queue, core/telemetry, core/notify, core/secrets, core/telemetry_parse, boxes/hamster, addons/bench |933 |
| addons/feedback.py | problems turned into briefs: the feedback intake and its walk, the failure-to-fix loop, the hamster review feed; off by default | `fb_file, feedback, failure_fixes, failures_digest, hamster_feed` | core/paths, core/config, core/secrets, core/history, core/landing/proof, core/telemetry_parse, boxes/hamster, core/derived | 880 |
| addons/media.py | paid media jobs under a daily limit, and the web search command | `duties, search` | core/paths, core/config, core/secrets, core/state, core/queue, core/telemetry | 900 |
| addons/research.py | persistent research track: question/objective/lineage ledger, solution-only relay and AFnF arm/referee briefs reusing frames, plateau referee, convergence back-off and MAP/LEDGER/HILL_CLIMB/SEAL artifacts | `load_ledger, new_question, lineage, relay_brief, arm_brief(s), referee_brief, plateau_referee, record_round, backoff, write_artifacts` | core/paths, core/prompt, core/queue | 544 |
| hooks/__init__.py | post-job checks loaded from this package and run against a job's diff and final text | `load_checks, run` | core/config | 70 |
| hooks/empty_done.py | check: a build claims done with no diff | `check` | - | 30 |
| hooks/oversized_review_diff.py | check: a diff too large to review | `check` | core/landing/state | 60 |
| hooks/unused_python.py | check: added Python names or imports nothing uses | `check` | - | 90 |
| hooks/swallowed_errors.py | check: added broad except with pass, or an except list widened to Exception | `check` | - | 60 |
| hooks/tests_deleted_weakened.py | check: removed test functions, net-removed asserts, or added skip/xfail | `check` | - | 60 |
| cli.py | arguments in, text out; the composition root: injects concrete boxes, media and duties into core/runner and core/scheduler | `main(argv)` | any | 1115 |

Budgets add up to about 27,000 lines, against 26,000 today.

## Current modules
Filled from six reading jobs (rearch-mod-*), each of which reads the code line by line. A row says what the module does, who calls it, what it reads and writes, and where it goes. Modules over 400 lines have a table that places every function.

| module | lines | does | who calls it | reads and writes | where it goes |
|---|---|---|---|---|---|
| swarm-land | 100 | lander CLI: retest one branch merged onto main in a throwaway worktree, then hand it to merge_train.run_tick; never merges, pushes or opens a PR itself | swarm-land.timer, an operator by hand, tests/test_landing_train.py | reads repo branches and the landing tests from routing.json; writes a throwaway worktree under ROOT/work (removed in a finally) and merge_train receipts | core/landing/cli.py, file removed |
