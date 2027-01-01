"""Every setting that differs between installations: its neutral default and its meaning, in one table.
Code reads a setting with get("section.key") or lane("name", "key"); a key that is not in the table raises, so nothing is configurable without
being listed by `swarm config` and in docs/REFERENCE.md. A default never names a machine, account, repo, session, provider or path of one user:
what an installation has not configured stays off."""
from __future__ import annotations

import json
import os
import pathlib
import re

from . import config

# What the site block's older keys mean; their neutral values are config.SITE_NEUTRAL.
_SITE = {
    "launcher": "Session that gets questions and blockers. The default name stands for nobody.",
    "coordinator": "Session that gets landing and queue reports. The default name stands for nobody.",
    "status": "Name reports are sent under and to.",
    "fallback": "Recipient of a finished job whose asker is unknown.",
    "audit": "Recipient of messages that only need to be on record.",
    "org": "Your GitHub organisation.",
    "bus": "Path of a message-bus command line tool. Empty: no bus messages.",
    "owners": "Session -> the repos it looks after; it gets their reports and lands them.",
    "desks": "A session -> the session that reads its mail.",
    "base_owners": "Sessions that may own a job id by its first word.",
    "retired": "A session that is gone -> the one that reads its mail.",
    "own_sessions": "Name prefixes of sessions that are restarted last.",
    "priv_reports": "Folder for reports that must not enter a repo.",
    "rulings": "Folder where a brief that asks for one row per branch leaves its table.",
    "workspace_roots": "Folders searched for a repo named without a path.",
    "private_paths": "Path patterns whose briefs stay off public lanes.",
    "project_prefixes": "Folder prefixes left out of project names in the token report, longest first.",
    "usual_places": "Folders a job is told to look in instead of searching the whole disk.",
    "routing_docs": "Documents whose lane table is kept up to date.",
    "first_repos": "Words on a brief's first line that put it at the front of the queue.",
    "first_jobs": "Job id prefixes that go to the front of the queue.",
    "supply_only": "Repo name -> regular expression of the only paths automatic module passes may read.",
    "supply_words": "Regular expressions of paths automatic module passes skip, besides vendored, test and build files.",
    "opencode_key": "Key file of the OpenCode lanes.",
    "agent37_key": "Key file of the Agent37 sandboxes.",
    "hamster_secrets": "Folder of the Hamster login files.",
    "hamster_instance": "Hamster instance to use.",
    "hamster_org": "Hamster organisation to use.",
    "opencode_db": "OpenCode's own database, read for token counts.",
    "token_usage": "File of token use written by another tool. Empty: not read.",
    "meters_file": "File of hand-read quota meters.",
    "mailbox_usage": "File with your Claude plan's use as JSON. Empty: that meter is not read.",
    "mailbox_registry": "File that maps mailboxes to sessions. Empty: none.",
    "mergiraf_bin": "Path of mergiraf when it is not on PATH.",
    "doctor_cache": "Cache folder of `swarm doctor`.",
    "sysstat_dir": "Folder of sar files for host load history. Missing: skipped.",
    "local_state": "Folder of local state a job may not land.",
    "ledger": "Folder of your task ledgers. Empty: the folder above the swarm's.",
    "drafts": "Folder outside git for the drafts a job writes. Empty: one beside the ledgers.",
    "repeats": "File of repeated requests. Empty: none.",
    "dup_lint": "Path of a duplicate-code checker. Empty: none.",
    "weekly_limit": "File with a weekly token limit. Empty: none.",
    "box_host": "SSH target of the job server the load alarm reads. Empty: skipped.",
    "box_key": "SSH key file for it.",
    "regress_to": "Session that gets the regression alarms. Empty: they are printed only.",
    "quota_session": "Session that reads signed-in browser pages for quota. Empty: no browser page request.",
}

# The same for config.TUNING_DEFAULTS.
_TUNING = {
    "job_token_cap": "Tokens after which an OpenCode job is stopped; its work so far is kept. 0: no cap.",
    "skip_superseded_reviews": "Skip the review of a commit that a newer one of its branch replaced.",
    "max_attempts": "Attempts before a job is listed in STUCK.md.",
    "rate_attempts": "Attempts of a job that a provider refused for its rate limit.",
    "go_max_age_s": "Age in seconds at which a quota reading no longer counts.",
    "meter_retry_s": "Seconds before a failed quota reading is tried again.",
    "mem_reserve_kb": "Memory kept free when jobs on this machine get their limits.",
    "heavy_bytes": "Tracked bytes above which a repo counts as heavy.",
    "hamster_max": "Longest diff, in bytes, that a Hamster lane reviews.",
    "default_priority": "Priority of a brief that sets none.",
    "provider_retry_s": "Seconds a provider rests after it refused a job.",
    "after_grace_s": "Seconds a brief with `after:` waits for a job id that does not exist yet.",
    "stream_quiet_s": "Seconds without output after which a finished answer counts as complete.",
    "stall_work_s": "Seconds without output before a build counts as stuck.",
    "stall_review_s": "Seconds without output before a review counts as stuck.",
}

# section.key -> (default, meaning). An empty default means the feature is off until it is set.
SETTINGS = {
    # who gets told, and with what
    "site.notify_cmd": ([], "Command that sends an alert to you, as a list; {to}, {kind}, {subject} and {text} are filled in. Empty: alerts go to the log only."),
    "site.session_cli": ("", "Path of a tool that lists and messages agent sessions. Empty: jobs never message a session."),
    "site.passthrough": ({}, "Extra `swarm` subcommands that run another program: name -> command list."),
    "site.sender": ("swarm", "Name the swarm signs its messages with."),
    "site.session_prefix": ("", "Prefix your terminal multiplexer puts before session names."),
    "site.adapters_dir": ("", "Folder with your own tool adapters, one file per tool (docs/ADAPTERS.md). Empty: only the built-in ones."),
    "site.host_name": ("", "Label for this machine in telemetry. Empty: the host name."),
    "site.job_rules": ("", "Text added to every job prompt, for example your tool-chain rules."),
    "site.asks_file": ("", "Path of a Markdown file with your open requests, one table row each (number, date, request, who, state). Empty: not used."),
    "site.asks_file_name": ("ASKS.md", "File name of the asks table in the ledger folder when site.asks_file is not set."),
    "site.asks_open_file": ("ASKS_OPEN.json", "File in the ledger folder with open asks cached as JSON. Empty: not read."),
    "site.fleet_tasks_file": ("FLEET_TASKS.md", "File in the ledger folder with fleet task rows. Empty: not read."),
    "site.gated_words": ([], "Regular expressions. A request that matches waits for you: no brief is drafted from it."),
    "site.automated_prefixes": ([], "First words of the ids of jobs that nobody waits for, besides the swarm's own; they end silently."),
    "site.todo_file": ("", "A Markdown list of steps only you can do; a dated entry for `operator` adds its line there. Empty: not used."),
    "site.todo_heading": ("", "Text of the heading its lines go under. Empty: the first heading."),
    "site.noop_ok_prefixes": ([], "Job id prefixes whose jobs may finish without changing a file."),
    **{f"site.{k}": (config.SITE_NEUTRAL[k], why) for k, why in _SITE.items()},
    # periodic housekeeping
    "ops.addons": ([], "Optional housekeeping groups the tick runs: operator (host upkeep, digest, ledgers) and feedback (briefs from user feedback)."),
    "ops.duties_off": ([], "Names of single tick duties to skip."),
    "ops.brief_tail": ("Keep the change small and run its check end to end.", "Text added to every brief the tick writes itself."),
    "ops.units": ([], "systemd user units the health check keeps running."),
    "ops.watch_sessions": ([], "Agent sessions the health check expects to be alive."),
    "ops.service_unit": ("swarm.service", "systemd user unit of the runner, for restart and age checks."),
    "ops.apt_upgrade": (False, "Install security updates with sudo apt-get in the quiet hours."),
    "ops.apt_reboot": (False, "Reboot when an update asks for it."),
    "ops.session_restart": (False, "Restart idle agent sessions after a tool update."),
    "ops.restart_protect": ("", "Regular expression of sessions that are never restarted. Needed for ops.session_restart."),
    "ops.quiet_hours": ([1, 5], "Hours (UTC) in which host upkeep may run: from the first up to the last."),
    "ops.digest_hour": (6, "Hour (UTC) of the daily digest."),
    "ops.deps_refresh": ([], "Repos whose lock files get a weekly refresh pull request."),
    "ops.deps_merge": (False, "Merge a dependency pull request once its checks pass."),
    "ops.deps_footer": ("", "Text at the end of a dependency pull request, for example a signature."),
    "ops.deps_tests": ("", "Test command for a dependency refresh. Empty: the repo's landing.tests command."),
    "ops.due_duties": ([], "Dated ledger entries the tick may act on, by key."),
    "ops.due_hourly": ([], "Of those, the entries that wake their session until they are closed: hourly at first, then at a doubling gap up to 24 h."),
    "ops.companion_repo": ("", "Repo in the workspace that the tick keeps installed from its main branch."),
    "ops.companion_install": ([], "Command that installs the companion repo, run in its checkout."),
    "ops.land_target": (0, "Merges a day you aim for; 0 shows none and raises no alarm."),
    "ops.ready_max": (0, "Reviewed branches waiting for two hours before an alarm; 0 is off."),
    "ops.disk_alarm_pct": (90, "Disk use that raises an alarm."),
    "ops.queue_low_wake": ([], "Sessions woken once when fewer than ten briefs were queued for ten minutes."),
    "ops.campaign_hold_s": (1200, "Seconds a campaign completion notice waits before the same asker is told again; the next notice carries the current totals."),
    "ops.timezone": ("", "Time zone of the reports, for example Europe/Lisbon. Empty: this machine's own."),
    "tick.daily_usd": (10, "Dollars a day at which the pay-per-use lanes stop."),
    "tick.promo_usd": (None, "Dollars a day at which the promo lanes stop. Unset: no limit."),
    "tick.offload_target_pct": (0, "Share of jobs you aim to run off this machine; 0 shows none."),
    # when a job moves off this machine, and what it may start here
    "tick.offload_load": (-1, "Load above which jobs move to a box. Negative: cores times tick.offload_load_frac."),
    "tick.offload_load_frac": (0.5, "Share of the cores that counts as loaded when tick.offload_load is negative."),
    "tick.offload_jobs": (5, "Jobs on this machine above which new ones move to a box."),
    "tick.offload_big_bytes": (0, "A repo with more tracked bytes than this runs on a box. 0: tuning.heavy_bytes."),
    "tick.offload_heavy_s": (0, "A job whose earlier run took this many seconds runs on a box. 0: not looked at."),
    "tick.host_floor": (3, "Jobs that can only run here may still start under high load while fewer than this many run here."),
    "tick.devin_floor": (3, "Jobs of the devin tool that may still start here under high load."),
    "tick.devin_stop_pct": (90, "Daily use of a Devin plan, in percent, that stops new paid jobs."),
    "schedule.host_reserve": (4, "Maximum host slots for host pins and fleet slots for queued host-only or SSH-denied briefs."),
    "schedule.host_jobs": (-1, "Jobs at a time on this machine. Negative: half the cores."),
    "schedule.host_cpu_pct": (0, "CPU ceiling of all jobs here together, in percent of one core. 0: half the cores."),
    "schedule.load_stop": (-1, "Load that stops new starts here. Negative: the number of cores."),
    "schedule.load_resume": (-1, "Load below which starts resume. Negative: three quarters of the cores."),
    "brief.kind_prefixes": ({}, "Job id prefixes you use for a kind of work, besides the ids the swarm writes itself: read_only (looks, changes nothing), scan and docs (light box), land (ends in a merge), solo (shares no box) -> list."),
    "brief.where_without_run_lanes": (["devin"], "Lanes whose briefs may set where: without also setting run (for a lane that always runs in a sandbox)."),
    "brief.ignored_lane_pins": ([], "Lanes whose pin runs as any: a brief naming one is taken as lane: any (preferring nothing, never waiting for that lane) and brief writers queue it as any."),
    "tick.meter_lanes": ([], "Lanes that need a working quota reading before they get more slots."),
    "tick.never_park": ([], "Lanes whose slots are never set to zero for a used-up quota."),
    "quota.target_pct": (25, "Share of a plan's window its lane aims to use, in percent."),
    "rebalance.live": (False, "Move slots between lanes. false: only log what it would do to REBALANCE.tsv."),
    "rebalance.ceiling": (8, "Most slots it gives one lane."),
    "rebalance.band": (10, "Points of quota use ahead of or behind an even spend that count as even."),
    "rebalance.moves": (3, "Most slots moved from one lane to another in one pass."),
    "rebalance.reversal_s": (1800, "Seconds before a move may be undone."),
    "rebalance.stale_s": (21600, "Age at which a quota reading no longer moves slots."),
    "rebalance.landed_hours": (24, "Hours over which the share of landed work is compared."),
    "rebalance.idle_s": (300, "Seconds without a start while work waits before a lane counts as idle."),
    "tick.self_fix": (False, "Let the swarm write briefs against its own code."),
    # landing
    "landing.no_merge": ([], "Parts of a remote URL whose repos are never merged by the swarm."),
    "landing.lane": ("any", "Lane for landing jobs."),
    "landing.parallel_tests": (1, "Repos whose landing tests run at the same time, and branches of one red-approved stack tested side by side on their own trees."),
    "landing.host_parallel": (2, "Landing tests that may run on this host at once when boxes are down; the pass already serves repos side by side."),
    "landing.per_tick": (15, "Branches of one repo tested in one landing pass."),
    "landing.wait_s": (600, "Seconds swarm-land waits for another landing pass to end."),
    "landing.undo_file": ("reports/UNDO_BRANCHES.txt", "List of branches that must never merge, one a line, under the swarm folder or the repo."),
    "landing.behaviour_files": ([], "Hook files of the coding agent that may land like any file; a live hook file not listed waits for its owner. A name or the end of a path."),
    "landing.verdict_words": ([], "Extra review verdicts recorded as the reviewer wrote them, for example \"ship-ok\"; \"not ship-ok\" counts too. They never merge a branch."),
    "landing.trailer": ("", "Trailer line for merge commits. Empty: none."),
    "landing.requirements_file": ("", "File a branch that changes code must also update, in repos that keep it, for example REQUIREMENTS.md. A branch without it lands with a note. Empty: not checked."),
    "landing.mergiraf_sha256": ([], "Accepted checksums of the mergiraf merge driver. Empty: any."),
    "landing.scan_repos": ([], "Repos, by name or path, whose branches may not land with a server address, a login, a key or a value of this file in their added lines."),
    "landing.scan_private_files": ([], "Path patterns of files in those repos that you never publish: names from this file may stand there, addresses, logins and keys may not. One without a slash means the top folder."),
    "landing.test_timeout_s": (1500, "Time limit of one landing test run."),
    "landing.remote_tests_cmd": ([], "Command that runs a test command on another machine; {dir} and {cmd} are filled in. Empty: tests run here."),
    # how much runs, and when a start waits
    "schedule.total": (4, "Jobs running at once, across all lanes."),
    "schedule.step_s": (10, "Seconds between two raises of a lane's cap."),
    "schedule.spacing_s": (1, "Seconds between two starts at one provider."),
    "schedule.limit_s": (1200, "Longest expected time of the jobs that swarm groom merges into one."),
    "schedule.hard_limit_s": (2400, "Time limit that no job passes, progress or not."),
    "schedule.progress_window_s": (300, "A job at its time limit runs on while its last output is newer than this."),
    "schedule.poll_s": (5, "Seconds between two checks of a running job."),
    "schedule.subq_max_bytes": (200000, "Longest diff sent to a review tool that has no checkout."),
    "limits.job_mem_max": ("4G", "Memory cap of one job on this machine."),
    "quota.go_stop_percent": ({}, "Used share of a plan window, in percent, at which its lanes stop: {rolling, weekly, monthly}."),
    "quota.go_plan_gateways": (["go"], "Gateways whose lanes draw on the flat Go plan quota (its meter and hold)."),
    "quota.lane_aliases": ({"command code": "commandcode", "open design": "opendesign", "go": "go"}, "Probe label aliases for METERS.md and QUOTA_CHROME provider cells: words -> gateway. Config entries add to or replace the defaults."),
    "quota.probes": ({
        "prime": ("https://api.primeintellect.ai/api/v1/billing/wallet?limit=1&offset=0", (), "balance"),
        "vercel": ("https://ai-gateway.vercel.sh/v1/credits",
            (("5h", "token_pass.window", "used", "limit", "resets_at", 100, 0),
             ("monthly", "token_pass", "remaining", "granted", "resets_at", -100, 1)), "vercel"),
        "stencil": ("https://cloud.stencil.so/v1/usage",
            (("5h", "windows.rolling5h", "usedFraction", None, "resetsAt", 100, 0),
             ("weekly", "windows.weekly7d", "usedFraction", None, "resetsAt", 100, 0)), "plan"),
        "go": ("https://opencode.ai/inference/go/v1/usage",
            (("5h", "usage.rolling", "percent", None, "resetsAt", 1, 0),
             ("weekly", "usage.weekly", "percent", None, "resetsAt", 1, 0),
             ("monthly", "usage.monthly", "percent", None, "resetsAt", 1, 0)), "go"),
        "commandcode": ("https://api.commandcode.ai/alpha/billing/credits",
            (("5h", "windowLimits.fiveHour", "used", "cap", "resetAt", 100, 0),
             ("weekly", "windowLimits.weekly", "used", "cap", "resetAt", 100, 0)), "cc"),
    }, "Quota probe profiles: name -> (url, windows, extra), window = (kind, path, used, cap, reset, scale, need_cap); cap None = already a percent or fraction; extra is balance, vercel, plan, go or cc. Config entries add to or replace the defaults."),
    "archive.keep": ([], "Jobs whose branches are never archived."),
    "archive.ledger_files": ([], "Files whose edit has to land: a branch that changes one is not archived as a report."),
    # limits
    "limits.min_free_mem_kb": (0, "Free memory needed to start a job. 0: a tenth of this machine's memory, at most 4 GB."),
    "limits.surge_load_per_core": (0.7, "Load per core below which extra jobs may start."),
    **{f"tuning.{k}": (config.TUNING_DEFAULTS[k], why) for k, why in _TUNING.items()},
    "tuning.token_cap_arm": (False, "Trial: only half the jobs run with tuning.job_token_cap."),
    # git identity
    "git.commit_name": ("", "Author name of job commits. Empty: the repo's own git config."),
    "git.commit_email": ("", "Author address of job commits. Empty: the repo's own git config."),
    # automatic work
    "fill.skip_words": ([], "Repos and paths whose name contains one of these are never picked for automatic scans."),
    "fill.kinds": ({}, "Scan texts by name, replacing or adding to the built-in ones."),
    "fill.tail": ("", "Text added to every automatic scan."),
    "fill.skip": (["gaps", "docs", "audit", "perf", "edge", "lint", "cover", "docs2", "slim"], "Scans that `swarm fill` does not queue."),
    "fill.surge": (["lint", "cover", "docs2", "edge", "perf", "slim"], "Scans used to fill free slots."),
    "fill.surge_max": (0, "Most scans and module passes queued by the swarm itself in one tick to fill free slots. 0: none."),
    "fill.swarm_repeat_h": (6, "Hours before a scan of a repo repeats when only the swarm has changed it: the first repeat after an outside commit, then 24 h, then weekly by the finished passes since the last outside commit."),
    "fill.supply_open": (6, "Module passes of one repo that may wait or run at a time."),
    "tick.refill_below": (0, "The tick runs `swarm fill` when fewer briefs than this are queued. 0: never."),
    "refill.enabled": (False, "Draft new briefs from the asks file when the queue runs low."),
    "refill.low": (40, "Queued briefs under which it drafts."),
    "refill.full": (60, "Queued briefs up to which it drafts."),
    "refill.lane": ("any", "Lane that drafts them."),
    "feedback.lane": ("any", "Lane that drafts briefs from feedback."),
    "groom.auto": (["file"], "Upkeep of the queue that changes it: file batches overlapping briefs and rv reviews, fill merges automatic scans of one repo, park sets old briefs aside. Without them it only says what it would do."),
    "groom.batch_n": (6, "Most jobs merged into one."),
    "groom.park_hours": (72, "Age at which a waiting brief may be parked."),
    "groom.park_pri": (8, "A brief of this priority or more urgent is never parked."),
    "groom.park_depth": (3, "Only a brief that was continued this many times, or is in STUCK.md, is parked."),
    "repos.extra_private": ([], "Paths of private repos outside the workspace."),
    # prompt frames; the neutral texts and values are in src/swarm/core/frames.json
    "research.id_prefix": ("resq-", "Prefix for research brief IDs and their relay, arm and referee templates."),
    "frames.enabled": (True, "Wrap a brief in the frame of its type."),
    "frames.ab": (1, "Share of the jobs that get a frame, 0 to 1. Below 1 is a trial that compares the two groups."),
    "frames.off_lanes": ([], "Lanes that never get a frame; `lane/kind` (rv, build, scan, plan) turns off one kind only."),
    "frames.build_good": (False, "Trial: add the line that says what a good build looks like."),
    "frames.context_pack": (False, "Trial: add a short pack of the files a build will need."),
    "frames.eval_gate": (False, "Use a prompt text only when `frame_evals.json` has a result for exactly that text."),
    "frames.salts": ({}, "Trial name -> word that splits its jobs in two groups; a new word makes a new split."),
    "frames.deepseek_line_models": (["deepseek"], "Model name parts that get frames.deepseek_line and the context-pack trial."),
    # clean-up, privacy, review
    "tidy.out_days": (14, "Days to keep job logs."),
    "tidy.archive_days": (190, "Days to keep archived logs."),
    "tidy.roots": ([], "Folders besides work/ and out/ in which clean-up may delete the worktrees of finished jobs."),
    "tidy.load_max": (0, "Load above which clean-up waits. 0: 0.7 per core."),
    "tidy.work_max_gb": (150, "Most space the worktrees of the jobs may take, in GB."),
    "tidy.min_free_pct": (15, "No job starts when less than this share of the disk is free and also less than tidy.min_free_gb."),
    "tidy.min_free_gb": (20, "The second half of that rule, in GB."),
    "tidy.tmp_globs": ([], "Extra name patterns in the temp directory that clean-up may delete after a day. \"name-*/file\": only when that file is inside. The swarm's own are built in."),
    "tidy.tmp_dirs": ([], "Folders in the temp directory whose entries clean-up may delete after three days, for example one a tool keeps its scratch files in."),
    "tidy.archive_dirs": ([], "Extra folders in the swarm directory whose week-old briefs move to done/."),
    "tidy.idle_tmp_days": (0, "Delete temp entries and session scratch files unused for this many days, unless open or holding unlanded git work. 0: off."),
    "tidy.box_env": ("", "The box.env file of a second machine that clean-up also tidies over ssh. Empty: none."),
    "privacy.markers": ({}, "Extra private words: name -> regular expression. A brief that matches never goes to a public lane."),
    "review.sensitive": ([], "Regular expressions. A change with a matching path or changed line keeps a full review; the low-risk shrink does not apply, for example \"(^|/)auth/\"."),
    "review.shrink_low_risk": (False, "Skip the review of docs-only changes and shorten the review of tiny ones."),
    "review.holdout": (0.25, "Share of jobs that keep the full review anyway, to compare against."),
    "review.tiny_lines": (15, "Most changed lines of a tiny change."),
    "review.ask_cmd": ({}, "Reviewers outside the lanes for `swarm ask`: name -> command list; {file} is the prompt file."),
    # pre-flight canary
    "verify.preflight": ("off", "Pre-flight checks before a review is queued: off, shadow (record only) or enforce (one repair turn, then hold the review). true means enforce, false off."),
    "verify.preflight_share": (100, "Percent of eligible jobs that get pre-flight, 0 to 100, chosen by a hash of the base job id so a retry stays in the same arm."),
    "verify.preflight_repos": ([], "Repo names that get pre-flight. Empty: all repos."),
    # a proxy of yours that holds the provider keys
    "gateway.url": ("", "Its local address, for lanes with via_gateway. Empty: off."),
    "gateway.key_file": ("", "File with its key."),
    # provider spend and balances read by `swarm costbench`
    "spend.readers": ({"opencode": {"reader": "go", "gateway": "go", "url": "https://opencode.ai/inference/go/v1/usage", "key": "opencode_key"}, "agent37": {"reader": "agent37", "box_provider": "agent37", "billing_url": "https://api.agent37.com/v1/billing", "usage_url": "https://api.agent37.com/v1/usage", "key": "agent37_key"}, "prime": {"reader": "prime", "gateway": "prime", "url": "https://api.primeintellect.ai/api/v1/billing/wallet?limit=1"}, "hamster": {"reader": "hamster", "gateway": "hamster"}, "zen": {"reader": "zen", "provider": "opencode zen"}}, "Provider spend readers for `swarm costbench`: name -> {reader, gateway or box_provider or provider, url, key}. Reader names are go, agent37, prime, hamster and zen."),
    "spend.no_balance_provider": ("opencode zen", "Provider key in telemetry rows whose pay-as-you-go spend is taken from served jobs because it has no balance API. Empty: none."),
    # the plan meter that exists only as a web page
    "meter.browser_model": ("", "Model of the Claude session that reads a lane with meter: browser. Empty: its default."),
    "meter.browser_permission_mode": ("", "Permission mode of that session. It runs unattended in your own signed-in browser: a mode that asks cannot finish, one that does not ask may do anything there. Empty: its default."),
    # prices, reports, media, search
    "prices.models": ({}, "Dollars per million tokens: part of a model id -> {in, out, cache}; the longest match counts. A model without a price is shown as unknown."),
    "pulse.targets": ({}, "Targets shown next to the figures in `swarm pulse`."),
    "pulse.baselines": ({}, "Earlier figures shown for comparison in `swarm pulse`."),
    "pulse.box_state": ({"agent37": {"busy": "live/a37_busy", "boxes": ".a37_boxes.json"}}, "Box provider -> files under the swarm folder that say how many boxes are busy and alive, for `swarm pulse`."),
    "pulse.box_budget_usd": (0, "Monthly box spend target in dollars for the box cost line in `swarm pulse`. 0: the selected provider's spend_month_usd setting, when it has one."),
    "media.base_url": ("", "Address of the media API (APIMart's request shape). Empty: media jobs are off."),
    "media.key": ("", "Its key, as env:NAME or file:PATH."),
    "media.default_models": ({}, "Media model per kind, video and music, each as MODEL or MODEL@VERSION (for video @RESOLUTION)."),
    "media.prices": ({}, "Dollars per unit: model -> price. A model without a price is refused."),
    "media.price_units": ({}, "What a price is for: model -> second, clip or track. Unset: seconds for video, one track for music."),
    "media.job_usd": (0, "Most one job may spend on media, in dollars. 0: media jobs are refused."),
    "media.day_usd": (0, "Most all jobs may spend on media in a day (UTC), in dollars."),
    "spotlight.url": ("", "Address of a service that shortens long tool output, for lanes with `spotlight`. Empty: off."),
    "spotlight.key": ("", "Its key file. Empty: the address is a proxy that adds the key."),
    "telemetry.export_names": ({}, "Provider name in the public export: lane -> name. A lane that is not listed shows its provider."),
    "telemetry.gateway_providers": ({"zen": "opencode zen", "opencode": "opencode zen", "opencode-go": "opencode go", "claudeapi": "anthropic api"}, "Gateway name of a lane -> provider name shown in reports."),
    "telemetry.provider_gateways": ({"opencode": "go"}, "Provider name in a cost row -> gateway name of its lanes, for a provider whose row name is not its gateway."),
    "telemetry.lineage_rules": ([["deepseek-v4.1-flash-astra", "unconfirmed"], ["deepseek-v4.1-flash", "family=deepseek-v4.1-flash"], ["particle-1", "post-trained on DeepSeek V4.1 Flash (Vercel listing)"], ["intellect-4", "likely DeepSeek V4 architecture, unconfirmed"], ["subq-savant", "unconfirmed"], ["swe-2-1-max", "unconfirmed"], ["swe-2-1", "unconfirmed"], ["alias:auto", "unconfirmed"]], "What is known of a model's lineage: list of [part of the model key, lineage]. The first match counts; otherwise unconfirmed."),
    "telemetry.model_key_rules": ([["deepseek.*v4(?:\\.|-|p)1.*flash.*astra", "deepseek-v4.1-flash-astra"], ["deepseek.*v4(?:\\.|-|p)1.*flash", "deepseek-v4.1-flash"], ["subq-savant", "subq-savant-1.4"]], "Canonical model key rules: list of [regular expression, model key]. The first match counts."),
    "telemetry.study_from": ("", "First day (YYYY-MM-DD) of the daily token study of site.token_usage. Empty: the first recorded job."),
    "schedule.restart_min_gap_s": (0, "Seconds between two restarts of the service for new code; `swarm restart --now` ignores it (do not use it for releases)."),
    "search.url": ("", "Address of a web search API for jobs. Empty: off."),
    "search.key": ("", "Its key, as env:NAME or file:PATH."),
    # boxes: other machines that run jobs
    "sandbox.provider": (["ssh", "agent37"], "Box providers to try, in order: a file name in src/swarm/boxes/providers or in sandbox.provider_dir."),
    "sandbox.provider_dir": ("", "Folder with your own box providers, one Python file each."),
    "sandbox.run_timeout_s": (1800, "Time limit of a where: sandbox command."),
    "sandbox.group_max": (3, "Most briefs of one repo that share a box run, 1 to 6."),
    "sandbox.box_wait_s": (3600, "Seconds a heavy brief waits for a free box before it runs here."),
    "sandbox.cache_dir": ("", "Directory for cached git bundles. Empty: swarm-snap-cache in your cache directory."),
    "sandbox.host_repo": ("", "Repo a Devin cloud sandbox is started from, as owner/name."),
    # publishing a copy of the repository
    "export.public": ([], "Values of this file that may appear in the public copy, for example the name of your public organisation."),
    "export.private": ([], "Further words the public copy must not contain."),
    "export.remote": ("", "Git address of the public copy. Empty: nothing is published."),
    "export.author": ("", "`Name <address>` on the public commits. Empty: as on the last public commit; the first one gets a neutral name."),
    "export.alert": ("", "Session that is told when a sync fails. Empty: nobody."),
    "export.test_cmd": ("", "Shell command that tests the public copy, run in it. Empty: its own test suite."),
    "export.review_cmd": ([], "Command that must accept the added lines before they are published; {file} is the list. Empty: the scan alone decides."),
    # the user's own server
    "sandbox.ssh.host": ("", "Address of your job server. Empty: none."),
    "sandbox.ssh.port": (22, "Its SSH port."),
    "sandbox.ssh.key": ("~/.ssh/id_ed25519", "Private key that logs in there."),
    "sandbox.ssh.slots": (1, "Jobs at a time on it."),
    "sandbox.ssh.lease_s": (10800, "Seconds after which the server takes a job user back. Keep it above the longest job: a job that timed out twice runs with twice its lane's time_limit_s."),
    "sandbox.ssh.deny": (["secrets"], "Words in a repo's path or origin address that keep it off the server. Your list replaces the default; [] denies nothing."),
    "sandbox.ssh.admin": ("swarm", "Admin user on your job server."),
    "sandbox.ssh.pools": (["swarm"], "Lease pools on it: jobs use the first, the checks look at all."),
    "sandbox.ssh.tools": ("", "Manifest of tools to install on it."),
    "sandbox.ssh.mirror": ("", "Directory on it that mirrors your repos. Empty: no mirror."),
    "sandbox.ssh.mirror_list": ("", "File that lists what to mirror. Empty: nothing is sent."),
    # local container sandbox (Docker or rootless Podman)
    "sandbox.docker.runtime": ("auto", "Container runtime for local sandboxes: auto (docker, else podman), docker or podman."),
    "sandbox.docker.image": ("swarm-sandbox:latest", "Image a local container sandbox starts from (see examples/docker/Dockerfile)."),
    "sandbox.docker.slots": (2, "Jobs at a time in local containers."),
    "sandbox.docker.pids_limit": (512, "Most processes in one container."),
    "sandbox.docker.memory": ("4g", "Memory limit of one container."),
    "sandbox.docker.cpus": (2, "CPU limit of one container."),
    "sandbox.docker.workspace": ("/workspace", "Writable work directory inside the container."),
    # Agent37 boxes
    "agent37.pool_max": (4, "Boxes at a time."),
    "agent37.max_uses": (5, "Jobs after which a box is deleted."),
    "agent37.max_age_s": (10800, "Age at which a box is deleted."),
    "agent37.box_types": ({"review": "default", "scan": "default", "docs": "default", "build": "vm"}, "Instance type per kind of job: default, vm or performance."),
    "agent37.resources": ({"cpu": 2, "memory": 4, "disk": 12}, "Size of a box: cores, GB of memory, GB of disk."),
    "agent37.big_tree_bytes": (1_000_000_000, "A tracked tree above this size always gets a vm box."),
    "agent37.template": ("agent37-ubuntu", "Template of vm and performance boxes."),
    "agent37.default_template": ("agent37-base", "Template of default boxes."),
    "agent37.opencode_version": ("1.19.6", "opencode version installed on a box whose own is too old."),
    "agent37.idle_timeout_s": (300, "Seconds of no use after which the provider puts a box to sleep."),
    "agent37.auto_delete_s": (3600, "Seconds after which the provider deletes a sleeping box."),
    "agent37.reap_idle_s": (120, "Seconds an unused box is kept when the queue is empty."),
    "agent37.hot_idle_s": (600, "Seconds an unused box is kept while work is queued."),
    "agent37.sweep_s": (1800, "Seconds between two looks for boxes no job owns; at least 1800."),
    "agent37.retry_s": (1800, "Wait after the provider refused a call."),
    "agent37.retry_max_s": (21600, "Longest such wait; it doubles until then."),
    "agent37.min_balance": (0.05, "Balance in dollars at which boxes are deleted and no new one is made."),
    "agent37.balance_alert": (0.10, "Balance in dollars that raises an alert."),
    "agent37.spend_month_usd": (50, "Spending pace per month that raises an alert. It stops nothing."),
    "agent37.low_use_jobs": (5, "Fewer box jobs than this in a day raise an alert."),
}

# Optional keys of one lane. No code may test a lane's name: what a lane can do, costs or needs is said here.
LANE_SETTINGS = {
    "bin": ("", "Program to run. Empty: the tool's usual name on PATH."),
    "service_tier": ("", "Service tier passed to a tool that has one."),
    "provider": ("", "Provider name for reports. Empty: the gateway."),
    "billing": ("", "free, plan (a flat subscription), promo (credit that runs out) or payg (each job costs money)."),
    "strong": (False, "Use this lane for a second try after a job changed nothing."),
    "reserve": (False, "Takes only jobs that waited long or failed elsewhere."),
    "only": ("", "rv: this lane takes reviews only; build: no reviews; a comma list of brief types (build, review, scan, plan): only those, plus jobs pinned to the lane. Empty: every type."),
    "any": (True, "false: takes only jobs that name this lane (or a lane in also_takes), never `lane: any`."),
    "also_takes": ([], "Lanes whose pinned jobs this lane may take too."),
    "keep_pins": ("", "What happens to a job pinned to this lane while it is busy. wait: no other lane takes it for the first ten minutes; always: never, except a sandbox command on a lane that can use boxes. Empty: a lane that is free may take it."),
    "defer_to": ("free", "Pool that gets a public `lane: any` job first when it has a free lane, from wait_s until the job is 30 minutes old. Default: free (every free lane); empty turns it off; a free lane never defers."),
    "brief_max": (0, "Longest brief in bytes. 0: no limit."),
    "spacing_s": (0, "Least seconds between two starts, when more than the schedule's."),
    "stall_s": (0, "Seconds without output before a job counts as stuck. 0: the default for its type."),
    "wait_s": (0, "Seconds a job waits here before it is left to the pool in defer_to."),
    "offload_key": (False, "Its key may be sent to a rented sandbox."),
    "meter": ("", "How its quota is read: prime, vercel, stencil, go or commandcode; or browser, which starts a Claude session on the signed-in Fireworks page. Empty: by its gateway, when that is one of these names."),
    "quota_target": (0.5, "Share of its plan window to aim for."),
    "quota_windows": ([], "Quota windows of its plan: rolling, daily, weekly, monthly."),
    "free_models": ([], "Models of this lane that cost nothing."),
    "floor_usd": (0.0, "Balance in dollars at which the lane takes no job, for a tool that reports one."),
    "label": ("", "Name used in commit trailers. Empty: the model."),
    "plan_usd": (0, "Price of its subscription, in dollars per plan_period."),
    "plan_period": ("", "What plan_usd pays for: day, week, month or year."),
    "plan_renews": ("", "Next renewal date of its plan, YYYY-MM-DD. Shown in the plan report."),
    "daily_usd": (0, "Dollars a day at which this pay-per-use lane stops. Unset: tick.daily_usd."),
    "floor_usd": (0, "Account balance at which this lane stops. Unset: not checked."),
    "job_usd": (0, "Dollars after which a running job is stopped. 0: no limit."),
    # its provider, for a tool that runs any model
    "base_url": ("", "Address of an OpenAI-compatible API. Empty: a provider the tool knows itself."),
    "key": ("", "File with its key."),
    "native": (False, "Its address speaks the Anthropic Messages API."),
    "via_gateway": (False, "Send its calls through your own proxy (gateway.url). The lane setting gateway: true turns this on."),
    "pool": ("", "Name shared by lanes that run the same model: a job for one of them may go to another."),
    "fallback": (False, "Leave it out of its pool: it runs only when the others cannot. Without billing it also counts as payg."),
    "models": ([], "More models a brief may name for it."),
    "options": ({}, "Request options for its model, for example {\"reasoningEffort\": \"high\"}."),
    "effort": ("low", "Thinking effort, for a tool that takes one. Empty: low."),
    "limit": ({}, "Its model's limits, {context, output} in tokens, so that long jobs are compacted in time."),
    "tiers": ({}, "Model per priority: {priority: N, high: {model, body}, normal: [{model, body, fallback_on_429}]}. Jobs of priority N or more use high; an entry without model uses the lane's model."),
    "boost": ({}, "Another model for a while: {model, until, cap, variant}. It ends by itself, or after three provider errors in a row."),
    "auto_boost": (True, "Let a meter read write this lane's timed boost. false: never write one; a pinned lane stays on its model."),
    "zdr": (False, "Ask the provider for zero data retention, where it takes the x-cmd-zdr header. Unset: judged by base_url."),
    "light_model": ("", "Model for reviews, for a tool that runs its own models."),
    "trailer": ("", "Commit trailer of its jobs, Name <address>. Empty: none."),
    "trailer_by_model": ({}, "The same per model, model -> trailer. Its keys are also the models a brief may name."),
    "codemode": ({}, "Trial of another program for a share of its jobs: {bin, share, types}."),
    "spotlight": ({}, "Trial of an OpenCode plugin for a share of its jobs: {share, repos, types}."),
    # its quota and its price
    "reset": ("", "When its budget starts again: daily, weekly:DAY, monthly:DAY or rolling:SECONDS."),
    "windows": ([], "Quota windows as in quota_windows, or price windows: {days, utc, price_mult}."),
    "budget_jobs": (0, "Jobs it may start before its reset. 0: not counted."),
    "meter_url": ("", "Address that tells what is left of its quota."),
    "max_cap": (0, "Highest cap it may be given, 1 to 8."),
    "backlog_offpeak": (False, "Queue more work for it while its price window is cheap."),
    "price_in": (0.0, "Dollars per million input tokens."),
    "price_out": (0.0, "Dollars per million output tokens."),
    "price_cache_read": (0.0, "Dollars per million cached input tokens."),
}

QUEUE_LOW_N = 10   # the queue floor: under it the queue_low_wake sessions are woken and tune() runs the fill duties


def _dig(cfg, key):
    node = cfg
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node: return None
        node = node[part]
    return node


def _live(cfg):
    return cfg if cfg is not None else config._parsed(config.active_path())


def get(key, cfg=None):
    """The configured value of one setting, else its default. cfg: an already loaded config; the live file otherwise."""
    default = SETTINGS[key][0]
    value = _dig(_live(cfg), key)
    return default if value is None else value


def only_types(only):
    """The brief types a comma list in a lane's `only` names."""
    return {x.strip() for x in str(only).split(",") if x.strip()}


def lane(name, key, cfg=None):
    """One optional setting of a lane, else its default. name: a lane name, or the lane's own config object."""
    default = LANE_SETTINGS[key][0]
    row = name if isinstance(name, dict) else _dig(_live(cfg), "lanes") or {}
    if not isinstance(name, dict): row = row.get(name)
    value = row.get(key) if isinstance(row, dict) else None
    return default if value is None else value


def effective_lane(want, cfg=None):
    """The lane a brief pin runs on: any for a lane in brief.ignored_lane_pins, else the pin itself."""
    return "any" if want in (get("brief.ignored_lane_pins", cfg) or []) else want


def unpinned_text(text, cfg=None):
    """Brief text with an ignored lane pin queued as lane: any; unchanged otherwise."""
    m = re.search(r"(?m)^lane:[ \t]*(\S+)", text or "")
    if not m or effective_lane(m[1], cfg) == m[1]: return text
    return text[:m.start(1)] + "any" + text[m.end(1):]


def lanes_with(key, cfg=None, value=None):
    """Names of the lanes that set key (to value, when given): the replacement for a list of lane names in code."""
    rows = _dig(_live(cfg), "lanes") or {}
    return [n for n, row in rows.items() if isinstance(row, dict) and (lane(row, key) == value if value is not None else bool(lane(row, key)))]


def load_stop(cfg=None):
    """The host load at which starts wait."""
    value = float(get("schedule.load_stop", cfg))
    return value if value >= 0 else float(os.cpu_count() or 1)


def path(key, cfg=None):
    """A setting that is a path, ~ expanded; None when unset."""
    value = get(key, cfg)
    return pathlib.Path(os.path.expanduser(value)) if value else None


def session_cli(cfg=None):
    """The command that lists and messages sessions: site.session_cli, else $CRSS; "" means no messaging, whatever is on PATH."""
    return os.path.expanduser(get("site.session_cli", cfg) or os.environ.get("CRSS") or "")


def alert_cmd(subject, text, cfg=None):
    """site.notify_cmd with its fields filled in; an empty list when none is set."""
    return [os.path.expanduser(a).replace("{subject}", subject).replace("{text}", text) for a in get("site.notify_cmd", cfg)]


def problems(cfg):
    """Settings whose type differs from their default's, one line each."""
    out = []
    def check(label, default, value):
        if label == "verify.preflight":
            if value is not None and not (isinstance(value, bool) or value in ("off", "shadow", "enforce")):
                out.append(f"verify.preflight: must be off, shadow, enforce, true or false (got {value!r})")
            return
        if label == "verify.preflight_share":
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100):
                out.append(f"verify.preflight_share: must be a number 0..100 (got {value!r})")
            return
        if value is None or (isinstance(default, (int, float)) and not isinstance(default, bool) and isinstance(value, (int, float)) and not isinstance(value, bool)): return
        if not isinstance(value, type(default)): out.append(f"{label}: must be {_kind(default)} (got {type(value).__name__})")
    for key, (default, _) in SETTINGS.items(): check(key, default, _dig(cfg, key))
    for name, row in (cfg.get("lanes") or {}).items() if isinstance(cfg.get("lanes"), dict) else ():
        for key, (default, _) in LANE_SETTINGS.items():
            if isinstance(row, dict): check(f"lanes.{name}.{key}", default, row.get(key))
    return out


def rows(cfg=None):
    """(key, configured value or None, default, meaning) of every setting, for `swarm config` and the reference page."""
    cfg = _live(cfg)
    out = [(k, _dig(cfg, k), d, why) for k, (d, why) in SETTINGS.items()]
    return out + [(f"lanes.NAME.{k}", {n: row[k] for n, row in (_dig(cfg, "lanes") or {}).items() if isinstance(row, dict) and k in row} or None, d, why)
                  for k, (d, why) in LANE_SETTINGS.items()]


def reference():
    """The settings table of docs/REFERENCE.md."""
    cell = lambda v: json.dumps(v).replace("|", "\\|")
    return "\n".join(["| Key | Default | Meaning |", "|---|---|---|"] + [f"| `{k}` | `{cell(d)}` | {why} |" for k, _, d, why in rows({})])


def _kind(default):
    return {bool: "true or false", int: "a number", float: "a number", str: "text", list: "a list", dict: "an object"}[type(default)]


def commit_env(name, email, env=None):
    """Environment for a commit the swarm makes: git.commit_name and git.commit_email as author and committer; empty keeps the repo's own."""
    env = dict(os.environ if env is None else env)
    if email: env.update(GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_EMAIL=email)
    if name: env.update(GIT_AUTHOR_NAME=name, GIT_COMMITTER_NAME=name)
    return env
