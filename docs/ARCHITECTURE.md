# Architecture
How the swarm is built, module by module. Updated in the same merge as the code. `tests/test_architecture.py` reads the tables below: a module without a row or an import a row does not allow fails the test.

## In one minute
A **brief** (a text file with a short header) enters the **queue**. The **allocator** decides how many jobs each lane may run. The **runner** gives a brief to a lane, and the worker runs it with one provider, on this host or in a box. The result is a branch, a structured JSON receipt, and a row in the unified SQLite database (`telemetry.db` WAL, mirrored to `STATUS.tsv`). **Landing** tests, requests an async review, re-tests if a reviewer committed, merges `--no-ff`, and archives the branch and its copies. **Reports** only read `telemetry.db` (`mode=ro`). The **scheduler** builds the 15-minute sweep line and insights for ops_loop. `app.py` is the composition root that wires boxes and add-ons into core.

<picture><source media="(prefers-color-scheme: dark)" srcset="images/architecture-dark.png"><img alt="Architecture: cli.py wires three groups together: the core modules (paths, config, brief and history, the task database, slot allocation, landing, notices and scheduling), the plug-in box providers, and the add-ons for reports and operator duties, which are off by default." src="images/architecture-light.png" width="440"></picture>

## Rules
1. The CLI imports add-ons, core and `adapters/probe.py`. Core imports neither adapters nor add-ons: `app.py` tells `core/tools.py` which folders hold tool adapters, and core asks `tools.of(lane)` for what a tool can do. An adapter imports only core tools, settings, config, secrets and paths, and the client of its own service in `boxes/`.
2. An import inside a function counts like any other. It is not a way around rule 1.
3. One owner for each kind of state. Other modules ask the owner; they never open the file.
4. No server, key file, person, session or private repo is named in the code. Those are config: an installation's own names and paths are the `site` block (`config.site(key)`), every other choice is a row in `core/settings.py`. Behaviour follows a lane's settings, not its name; core still knows some providers by name, and new code adds none.
5. A module does one job. When it needs "and" to describe it, split it.
6. A move takes one owner, points every caller at it and deletes the old code in the same merge.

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
Code lives in `src/swarm/` (the `swarm` file at the root is a few lines that call `swarm.cli`; a built wheel ships the package with its data files).

| module | one responsibility | public interface | may import |
|---|---|---|---|
| core/flat.py | forwards an old flat module's attributes to the package modules that own them now; registered copies resolve state through their module, unregistered copies use their own globals | `forward(flat, *owners, ctx=())` | - |
| core/paths.py | where state and code are | `ROOT, CODE, tool(name), job_config_home()` | - |
| core/mirror.py | public mirror status line from mirror.json | `line(root)` | - |
| core/config.py | read, check and save the one config file | `load(), save(change), lane(id), repo(name)` | core/paths, core/tools |
| core/settings.py | every optional setting: neutral default and meaning | `get(key), lane(name, key), problems(cfg)` | core/config |
| core/tools.py | the tool a lane names: the adapter interface, its neutral defaults, and the lookup in the adapter folders (docs/ADAPTERS.md) | `Tool, Job, Done, configure(folders), of(lane), names(), problem(lane)` | - |
| core/secrets.py | turn `env:` and `file:` references into keys; remove keys from text | `get(ref), scrub(text)` | core/paths |
| swarm/__init__.py | package root: what `swarm.*` imports | - | - |
| core/__init__.py | package root of core | - | - |
| core/state.py | brief format and job history | `parse_brief(), append(), rows(), last(id)` | core/config, core/paths, core/secrets, core/settings, core/task |
| core/brief.py | canonical brief parser, checker and repair, and the brief write-file list | `parse(), render(), problems(), repair(), body_write_files(), review_sha()` | core/config |
| core/receipt.py | structured JSON job receipt writer | `Receipt, write_receipt(), receipt_path()` | - |
| core/causes.py | single canonical failure cause classifier | `classify_error()` | - |
| core/task.py | task and state rows in SQLite (telemetry.db WAL): tasks, attempts | `open_task, set_step, land_task, archive_task, record_attempt, close_gone, get_task, find_tasks, init_schema` | - |
| core/telemetry.py | event store and its read-only views; one SQLite file, telemetry.db in WAL mode, holds task/attempt/message, never a second db | `record(event), query(view), ingest(), ingest_host()` | core/brief, core/config, core/flat, core/history, core/landing/proof, core/landing/restack, core/landing/review, core/landing/state, core/paths, core/quota, core/secrets, core/settings, core/state, core/task, core/telemetry_boxes, core/telemetry_export, core/telemetry_host, core/telemetry_ingest, core/telemetry_parse, core/telemetry_schema, core/telemetry_views, core/tools |
| core/telemetry_parse.py | text and log parsing outside the database: Claude session/stream records and costs, box log lines, receipts and failure classification | `claude_usage, claude_stream_totals, box_line, box_tokens, box_res, hamster_line, devin_usage, tool_log_vals, usage_note, media_receipt, settings_of, subq_log, clean_lines, last_error, classify` | core/causes, core/paths, core/secrets, core/settings, core/tools |
| core/telemetry_views.py | read-only telemetry.db scorecard and digest views: lane/provider/model rollups, failure and results splits | `coverage_alarms, results_split, lane_rows, lane_times_outcome, failure_rows, model_provider_rows` | core/config, core/settings, core/telemetry_parse |
| core/telemetry_schema.py | telemetry.db tables, view SQL and the user_version migration chain; migrations run against the caller's flat globals `T` (path and tree operations included) | `SCHEMA, MIGRATIONS, migrate` | core/config, core/task, core/telemetry_views |
| core/telemetry_boxes.py | Agent37 busy-vs-billed time: box create/delete events, recorded box jobs and daily spend; box provider/id fill including hamster lanes; caller state comes from `_T` | `a37_busy_billed, a37_busy_billed_rows, box_fill, hamster_fill` | core/tools |
| core/telemetry_host.py | read-only Hetzner sar/sysstat history into host_meter (load, cpu, memory, disk, job slot use); caller holds the connection | `parse_sar, slots_at, ingest` | core/config, core/settings |
| core/telemetry_export.py | public JSON export: provider/model/thinking/fast/boost detail plus one roll-up per provider, no ids or paths; caller state comes from `_T` | `export` | core/settings, core/telemetry_parse, core/telemetry_schema, core/telemetry_views |
| core/telemetry_ingest.py | read finished jobs into rows from STATUS events, opencode sessions, tool and box logs, plus historical backfill, root-aware parse/schema calls and the token-usage study rollup | `ingest, ingest_failures, outcome, insert_job, backfill, rollup_day, status_events, submitter, success_of, status_success, status_nochange` | core/config, core/history, core/settings, core/telemetry_parse, core/telemetry_schema, core/telemetry_views, core/tools |
| core/privacy.py | what a brief may be shown to | `scan(brief), allowed(brief, lane)` | core/config, core/settings, core/secrets, core/state, core/brief |
| core/derived.py | the job a brief derives from, for privacy inheritance | `source_ids, mark_derived, private_reason` | core/brief, core/privacy |
| core/queue.py | every change to a brief's place, plus the repo/privacy key used for compatible box groups | `add, take, complete, requeue, drop, list, cancel, id_holder, review_id_collision` | core/brief, core/paths, core/config, core/settings, core/state, core/privacy, core/history, core/task, core/landing/proof, core/landing/state |
| core/refill.py | read-only check briefs from the open rows of site.asks_file, and requeue of dropped jobs, when the queue is low or slots idle; a load-held queue is not empty | `run` | core/queue, core/config, core/settings |
| core/supply.py | module passes queued while a paid plan is under half its month | `supply, supply_repo, supply_lanes, vendored, marked` | core/config, core/settings, core/queue |
| core/campaign.py | jobs grouped by `campaign:`: report, landing plan, reconcile | `report, plan, reconcile` | core/paths, core/queue |
| core/notify.py | one filter and one digest for every outgoing message | `completion_push, post_bus` | core/paths, core/config, core/settings, core/state, core/task, core/history, core/brief, core/notify_batch, core/landing/state |
| core/notify_batch.py | which finished-job notices wait and go out together per asker | `quiet, add, flush` | - |
| core/history.py | canonical STATUS.tsv reader/writer with mtime cache | `parse_line(), rows(), last(id), append(), outcome(row), review_verdict_shas()` | core/brief, core/config, core/landing/state, core/paths, core/secrets, core/settings, core/state |
| core/groom.py | queue groom: drop dead briefs, dedupe, batch and park queued ones | `groom, groom_conf` | core/brief, core/config, core/settings, core/reviews, core/history, core/paths, core/landing/proof, core/landing/restack, core/landing/state, core/landing/batch |
| core/requeue.py | terminal rows against the landed ledger: rebuild a lost brief and queue one continuation | `scan, requeue_needs, repo_candidates` | core/history, core/queue, core/successors, core/config |
| core/successors.py | which job ids name the same work as an earlier one | `successor_job, sandbox_series` | core/queue |
| core/dropped.py | class every dropped.tsv row for `swarm drops` and the lost-work duty | `classify_dropped, render_dropped, build_redo` | core/requeue |
| core/rules.py | shared mapping lookup helpers used by the slot allocator | `_val, _u` | - |
| core/allocator.py | slots per lane inside the fixed total | `allocate, caps, rebalance` | core/config, core/state, core/queue, core/rules, core/settings |
| core/quota.py | plan quota windows, reset math, and meter readings | `quota_windows, quota_target, next_window_reset, go_meter` | core/paths, core/config, core/settings |
| core/pools.py | quota, pool and start rules for the runner, owning its shared state | `configure, pool_yield, used_up, eff_cap, meter_frac, go_ok` | core/quota, core/config, core/settings, core/tools |
| core/execute.py | a job's finish in git and its closing: receipts, WIP continuation, restarts, recovery, stop hooks | `configure, activity, receipt, save_wip, restart_row, stop_job, on_term, recover_taken, close_job` | core/paths, core/brief, core/causes, core/history, core/pools, core/receipt, core/task, core/telemetry_parse, core/config, core/landing/archive, core/settings, core/tools |
| core/jobproc.py | one job's process tree and systemd scope: resource sampling, OOM, start | `ResSampler, tree_stats, scope_name, scope_oom, job_popen` | - |
| core/worker.py | one job's execution and the lane worker loop: sessions, media, prompt framing, host and box runs, receipts, closing | `configure, session_receipt, run_session, media_step, run, worker, _emit_receipt` | core/brief, core/causes, core/clean, core/config, core/execute, core/jobproc, core/landing/state, core/paths, core/pools, core/prompt, core/receipt, core/settings, core/telemetry_parse, core/tools |
| core/reviews.py | which reviews run: one review per change (two if the config asks; changes review.sensitive names get an adversarial second review), and the checks that keep it that way | `configure, review_exists, skip_reason, queue_tested_reviews` | core/brief, core/history, core/derived, core/prompt, core/config, core/privacy, core/settings |
| core/gates.py | is an ok job's output good enough, and did a build job really change nothing | `configure, output_gate, accept, requeue_once, build_noop` | core/config, core/history, core/reviews, core/settings, core/telemetry_parse |
| core/prompt.py | the text a job is given | `build(brief, lane)` | core/paths, core/config, core/settings, core/state |
| core/claim.py | queue choice: normalize, park, take, and the block reasons show reports | `configure, take, queued_block, blocked_detail, overlapping_taken` | core/brief, core/config, core/derived, core/history, core/landing/state, core/pools, core/settings, core/tools |
| core/worktree.py | one job's checkout: make, save, clean | `configure, worktree, prior_branch, review_rebase, stray_marker` | core/pools, core/landing/state |
| core/clean.py | removing merged/clean worktrees, scratch files, and old out logs | `tidy, tidy_reap, tidy_repos` | core/paths, core/config, core/settings, core/state, core/history, core/tmp_scan |
| core/tmp_scan.py | inspect temporary entries and open paths for tidy | `open_paths, inspect_entry` | - |
| core/runner.py | the queue runner (`swarm run`): start, watch and finish jobs; the helpers still at the top of the repository arrive through `wire()` | `wire(), main()` | core/brief, core/flat, core/config, core/settings, core/quota, core/privacy, core/history, core/prompt, core/release, core/pools, core/reviews, core/gates, core/claim, core/worktree, core/execute, core/worker, boxes/pins, boxes/offload, boxes/group, core/jobproc |
| core/landing/__init__.py | package root of landing | `archive_branch, is_blocked_undo, load_undo_blocklist, sibling_branches` | core/landing/state |
| core/landing/state.py | git reads, undo blocklist, non-destructive archival, sibling closure, brief-requested files | `load_undo_blocklist, is_blocked_undo, archive_branch, sibling_branches, requested_files, input_file_warnings` | core/brief |
| core/landing/proof.py | is this work on main | `landed(repo, ref), record()` | core/paths, core/config, core/state, core/history, core/landing/state, core/settings |
| core/landing/ready.py | which branches may land, and why not | `candidates(repo)` | core/paths, core/config, core/state, core/history, core/queue, core/brief, core/landing/state, core/landing/review, core/landing/proof, core/landing/restack, core/landing/reject, core/telemetry_parse, core/reviews |
| core/landing/restack.py | move a branch onto a new base, in code | `restack(repo, branch)` | core/paths, core/config, core/state, core/landing/state, core/landing/proof |
| core/landing/batch.py | group queued briefs, fold or publish the batch, undo it | `chunks, rv_chunks, overlap_parts, rbb_text, unmerge` | core/brief, core/history, core/paths, core/landing/state |
| core/landing/review.py | verdict parsing | `parse_verdict, review_outcome` | core/telemetry_parse, core/settings |
| core/landing/train.py | the one landing pass: gather, order, pick, resolve state, stale base, bring up to date, test, review state, merge, tidy | `run_pass, Pass` | core/paths, core/history, core/task, core/landing/proof, core/landing/ready, core/landing/restack, core/landing/state, core/landing/branch, core/landing/testrun, core/landing/resolve, core/landing/reject, core/settings, core/landing/leaks |
| core/landing/branch.py | the pass's view of one repo: git and ledger helpers, holds, undo list, merge gates, train worktree, status line | `status_line, _tree_gate, _append_landed` | core/paths, core/history, core/config, core/landing/state, core/landing/proof, core/landing/ready, core/landing/restack, core/landing/resolve, core/landing/testrun, core/settings |
| core/landing/archive.py | close a branch and its copies after landing or drop, and audit the landed ledger (`swarm landed-verify`) | `close(repo, branch, why), scan, render` | core/paths, core/brief, core/config, core/state, core/history, core/task, core/queue, core/landing/state, core/landing/proof, core/landing/restack, core/derived, core/telemetry, core/landing/ready, core/settings |
| core/landing/testrun.py | pick a test command for a branch, run it on the host or on another machine, batch ready branches into one stack, and keep the tested rows current | `_run_tests, _batch_green, _tests_for, _refresh_tested` | core/paths, core/history, core/landing/proof, core/landing/ready, core/landing/restack, core/landing/resolve, core/landing/state, boxes/agent37, boxes/job, core/landing/testcmd, core/pools, core/settings |
| core/landing/leaks.py | private values in the lines a branch adds: kind and file:line, never the value | `scanned, found, added_lines` | core/config, core/privacy, core/settings, core/landing/state |
| core/landing/testcmd.py | pick the test command for a branch | `_tests_for, _uv_pytest` | core/landing/resolve |
| core/landing/reject.py | rejected work the lander must never pick up again: PR closed unmerged, reverted merge, rejected drop, or the same content renamed | `rejected(root, repo, branch)` | core/history, core/paths, core/landing/proof, core/landing/state, core/landing/restack |
| core/landing/resolve.py | merge-train conflicts and resolver briefs: merge-tree probes, the commands a resolver runs, the briefs and the resolver lifecycle | `_merge_tree, _how, _queue_resolve, _resolver_live, _take_review_commits` | core/history, core/paths, core/landing/proof, core/landing/ready, core/landing/state, core/config, core/derived, core/settings |
| core/release.py | build, check and switch releases | `deploy(sha), back()` | core/paths |
| core/scheduler.py | sweep line, insights and batching for ops_loop | `sweep_line, insights` | core/config, core/derived, core/paths, core/settings, core/tools |
| boxes/__init__.py | package root of sandbox box providers | - | - |
| boxes/base.py | shared HTTP and command reply helpers | `http, box_reply, reply_size, size_reply` | - |
| boxes/agent37.py | Agent37 API client and box provider: pacing, retries, create, upload, exec, fetch, delete, cost, sweep, warm pool | `create, upload, exec, fetch, delete, cost, sweep, _pool_take, release, _pool_drain, _pool_purge, watch` | adapters/opencode, boxes/base, boxes/pins, core/config, core/paths, core/settings |
| boxes/hamster.py | Hamster (tryhamster/Chief) MCP client and delivery-sandbox handling | `call, ask, sandbox, files, apply, main` | boxes/base, core/config, core/landing/state, core/settings |
| boxes/ssh.py | run a job on a second server over SSH: ship the inputs, start it, follow the log, bring the branch back | `create, drs, put, get, delete, slot_free` | boxes/agent37, core/config, core/settings, core/tools |
| boxes/devin.py | Devin cloud sandbox commands and file transfers | `drs, pick, put, get` | boxes/base |
| boxes/job.py | run any box job: snapshots and bundles, prepare, run_job/run_group and the branches a box returns, and the box's own commit message | `prepare, run_job, run_group, park_refs, adopt_own, drop_own, promote_refs` | boxes/devin, boxes/agent37, boxes/shared, core/landing/restack, core/secrets, core/settings |
| boxes/shared.py | shared per-project box inputs: resolve and refuse unsafe inputs, snapshot once per group and restore pristine before each member | `project_shared_inputs, check_shared_inputs, _shared_snapshot, _restore_shared_cmd, stage_shared_inputs, _project_top` | boxes/pins, core/pools, core/privacy |
| boxes/group.py | compatible queued briefs sharing one prepared box, with a separate worktree, run, patch and completion for each | `group_claim, group_open, group_finish` | core/brief, core/pools, core/queue, core/execute, core/settings, boxes/outputs, boxes/pins |
| boxes/mirror.py | what the SSH box holds at this host's paths (manifest read from the box), the job's own-tree link and the tick's change-triggered mirror sync | `lane_may, manifest, holds, unchanged, refs_cover, prelude, entries, sync_signature, sync_needed, sync_record, sync_recent, sync_lock, tick_sync` | core/pools, core/settings |
| boxes/pins.py | which briefs may run off this host: host-only names in a brief, the files and done reports a box may be sent, and why a pin stays | `configure, host_need, output_outside, host_file_brief, live_file_named, named_paths, read_only_job, box_ships_file, box_ships_report, done_reports_named, box_report, box_brief, write_ok, write_targets` | boxes/mirror, core/brief, core/settings |
| boxes/outputs.py | box error scrubbing, returned archive checks and home file write-back | `scrub_box_error, _tar_has_secret, land_writes` | core/secrets |
| boxes/offload.py | host load and box choice, box slots, report shipping, sandbox job path, grouped box dispatch, taking over box jobs after a restart, offload and the Agent37 sweeper | `configure, attach_boxes, reattach_boxes, box_record, host_reserved, host_slot, host_wait, host_busy, a37_only, offload_why, box_guards, box_take, devin_ok, sandbox_once, sandbox_run, offload, stream_error, keep_box_log, ship_done_reports, hamster_failure_reason, a37_watch, a37_sweeper` | boxes/agent37, boxes/devin, boxes/job, boxes/mirror, boxes/outputs, boxes/pins, boxes/providers/__init__, core/brief, core/config, core/execute, core/history, core/pools, core/secrets, core/settings, core/tools |
| boxes/providers/__init__.py | the box provider interface (its docstring is the specification) and the loader that lists this folder and `sandbox.provider_dir` | `load(directory), Provider` | core/settings |
| boxes/providers/ssh.py | your own server as a box provider | `available, ready, take, give, open` | boxes/ssh, boxes/mirror, core/pools |
| boxes/providers/agent37.py | Agent37 boxes as a box provider | `available, ready, open` | boxes/agent37, core/pools |
| boxes/providers/devin.py | a Devin cloud sandbox as a box provider | `available, ready, open` | boxes/devin, core/pools, core/settings, core/tools |
| adapters/devin.py | Devin | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths |
| adapters/hamster.py | Hamster: one prompt, or a build in its own remote sandbox | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths, boxes/hamster |
| adapters/probe.py | quota readings, the Fireworks dashboard meter and the FlyRouter spend guard | `read(lane), fw_meter, flyrouter_guard` | core/tools, core/settings, core/config, core/secrets, core/paths |
| adapters/claude.py | Claude Code | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths |
| adapters/codex.py | Codex CLI | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths |
| adapters/grok.py | Grok CLI | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths |
| adapters/opencode.py | OpenCode with any model of any provider | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths |
| adapters/subq.py | one prompt to the SubQ API | `core/tools.Tool` | core/tools, core/settings, core/config, core/secrets, core/paths |
| addons/__init__.py | package root of add-ons | - | - |
| addons/reports.py | shared report helpers, the provider verdict, the daily scorecard and the routing blocks in the docs | `run, value_rows, daily_rows, render_doc` | core/config, core/settings, core/state, core/telemetry, addons/rework |
| addons/rework.py | the git-history rework walk behind swarm stats: one history read and one file read per repo, landed shas classed kept, fixed later or reverted | `rework_counts` | core/config, - |
| addons/pulse.py | the one-screen swarm picture, with the done-but-not-landed count and box provider table | `collect, render, measure_bottlenecks, per_repo_line, landing_holds, box_table, box_table_lines` | addons/reports, addons/unlanded, addons/weekly, core/config, core/settings, core/history, core/release, core/landing/proof, core/landing/state, core/landing/restack |
| addons/unlanded.py | the done-but-not-landed count and the `swarm unlanded` rows, including reviewer branches holding unmerged code | `done_unlanded, done_unlanded_line, unlanded_rows, render, print_rows` | addons/reports, core/brief, core/config, core/history, core/state, core/telemetry, core/landing/archive, core/landing/proof, core/landing/ready, core/landing/review, core/landing/state |
| addons/weekly.py | the weekly 'is the swarm getting better' read behind one pulse line: this 7 d against the previous 7 d, telemetry only, and the per-day lines under it | `weekly_trend, weekly_line, weekly_lines` | addons/daily |
| addons/daily.py | the per-day readback: seven UTC days of commits and net code/test lines in the swarm repo, builds run, share landed, landed own repo vs other, tokens per landed job, and the plain-words line | `daily_rows, daily_lines` | - |
| addons/scorecard.py | LANES, SPEED_SETTINGS and SETTINGS TSVs and STATS.json/md | `run, write_stats` | addons/reports, addons/pulse |
| addons/tokens.py | token and quota report (`swarm tokens`) and the opencode tokens/s table | `main, run_summary` | addons/reports, core/config, core/state, core/telemetry, core/telemetry_parse |
| addons/views.py | what the `swarm` read verbs print: job lists, one job, the telemetry views | `job_list, job_show, stats_view, coverage_warnings` | core/brief, core/history, core/prompt, addons/reports, addons/stats_calc, core/notify |
| addons/stats_calc.py | the seeded bootstrap confidence ranges behind swarm stats, drawn with the standard library's samplers | `_bootstrap_share, _bootstrap_mean, _bootstrap_diff` | - |
| addons/bench.py | the daily per-lane bench readback from the telemetry views: lane_day rows inside the window only, then per-lane charts over the same windowed rows; `bench_write` and `study_write` write out/LANE_BENCH.md, LANE_BENCH.tsv and TOKEN_STUDY.md (the ops tick's `lane_bench` duty, once per UTC day, and `swarm bench --out DIR`) | `bench_rows, bench_charts, bench_view, bench_write, study_write` | addons/reports |
| addons/operator.py | duties for one operator's host and ledgers, and provider balance reads (`swarm costbench`); off by default | duties, `read_providers, runway_warnings` | core/config, core/settings, core/state, core/queue, core/telemetry, core/notify, core/secrets, core/telemetry_parse, boxes/hamster, addons/bench |
| addons/feedback.py | problems turned into briefs: the feedback intake and its walk, the failure-to-fix loop, the hamster review feed; off by default | `fb_file, feedback, failure_fixes, failures_digest, hamster_feed` | core/paths, core/config, core/settings, core/secrets, core/history, core/landing/proof, core/telemetry_parse, boxes/hamster, core/derived |
| addons/media.py | paid media jobs under a daily limit, and the web search command | `duties, search` | core/paths, core/config, core/settings, core/secrets, core/state, core/queue, core/telemetry |
| addons/feed.py | feed fairness for pool lanes: 24 h jobs against a cap-weighted fair share | `lane_counts, fair_shares` | addons/reports, core/telemetry |
| addons/land_share.py | which lane landed what share of the work, and the brief that asks why | `main, brief` | addons/reports, core/brief, core/config, core/history, core/landing/archive, core/landing/branch, core/landing/proof, core/landing/ready, core/landing/reject, core/landing/state, core/paths, core/telemetry, core/settings |
| addons/sync_public.py | keep the public copy of the repository level with main | `main(argv)` | addons/export_guard, core/notify, core/paths, core/settings |
| addons/export_guard.py | make the public copy of a commit and refuse it when it holds a secret, an address or a value of the private config (`scripts/export.sh` calls it) | `export(repo, ref, out), check(out, repo_env, strict), main(argv)` | core/config, core/paths, core/privacy, core/settings |
| addons/research.py | persistent research track: question/objective/lineage ledger, solution-only relay and AFnF arm/referee briefs reusing frames, plateau referee, convergence back-off and MAP/LEDGER/HILL_CLIMB/SEAL artifacts | `load_ledger, new_question, lineage, relay_brief, arm_brief(s), referee_brief, plateau_referee, record_round, backoff, write_artifacts` | core/paths, core/prompt, core/queue |
| hooks/__init__.py | post-job checks loaded from this package and run against a job's diff and final text | `load_checks, run` | core/config |
| hooks/empty_done.py | check: a build claims done with no diff | `check` | - |
| hooks/oversized_review_diff.py | check: a diff too large to review | `check` | core/landing/state |
| hooks/unused_python.py | check: added Python names or imports nothing uses | `check` | - |
| hooks/swallowed_errors.py | check: added broad except with pass, or an except list widened to Exception | `check` | - |
| hooks/tests_deleted_weakened.py | check: removed test functions, net-removed asserts, or added skip/xfail | `check` | - |
| app.py | the composition root: hands the concrete boxes, landing, media and notices to core/runner and core/landing | `wire(), runner(), routing` | adapters/probe, addons/export_guard, addons/feed, addons/land_share, addons/media, boxes/agent37, boxes/hamster, boxes/job, boxes/ssh, core/config, core/history, core/landing/archive, core/landing/branch, core/landing/leaks, core/landing/proof, core/landing/ready, core/landing/resolve, core/landing/restack, core/landing/testrun, core/landing/train, core/notify, core/paths, core/privacy, core/quota, core/runner, core/settings, core/telemetry, core/tools |
| cli.py | arguments in, text out; loads `ops_loop` and `fill` by name when their verb runs | `main(argv)` | adapters/probe, addons/bench, addons/feed, addons/feedback, addons/media, addons/operator, addons/pulse, addons/reports, addons/research, addons/scorecard, addons/sync_public, addons/tokens, addons/unlanded, addons/views, app, boxes/agent37, boxes/hamster, boxes/mirror, boxes/offload, core/allocator, core/brief, core/campaign, core/claim, core/config, core/derived, core/history, core/landing/archive, core/landing/batch, core/landing/branch, core/landing/proof, core/landing/ready, core/landing/state, core/landing/train, core/mirror, core/notify, core/paths, core/privacy, core/prompt, core/queue, core/quota, core/release, core/requeue, core/reviews, core/settings, core/telemetry, core/tools |
| fill.py | the backlog filler (`swarm fill`): queues scans and reviews when lanes are idle | `main(argv)` | cli, core/config, core/settings, core/landing/restack, core/paths |
| ops_loop.py | the 15-minute tick (`swarm ops`): the ordered list of duties, each a function in core or an add-on | `main(argv), DUTIES` | any |
