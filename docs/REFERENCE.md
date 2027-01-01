# Swarm Factory reference

What a daily user needs: commands, the brief format and the config file. To install, follow the [README](../README.md). For the design, read [HOW_IT_WORKS.md](HOW_IT_WORKS.md).

Run commands as `current/swarm <command>` from the swarm checkout. `current` points at the deployed release. Commands that change state refuse to run from an undeployed copy. `current/swarm <command> --help` prints every option.

The command table below covers the common ones. The full registry, with aliases and arguments, is `src/swarm/commands/__init__.py`; `swarm --help` lists the command names. `swarm hamster ...` is a separate hamster command handled by `boxes/hamster.py`.

## Commands

### Run the queue

| Command | What it does |
|---|---|
| `run` | The queue runner, in the foreground. Ctrl-C saves unfinished work and requeues it. |
| `drain` | Start no new jobs. Running jobs finish. It ends with `resume`, or by itself after 4 hours. |
| `resume` | Allow starts again. |
| `doctor [LANE...]` | Without a lane, list every outside program as found or missing with its install command. With lanes, make one real model call per lane and quote the exact error if it fails. `--install` installs missing needed programs and lane tools (`--dry-run` shows them, `--all` takes every one). |
| `caps [LANE=N...]` | Show or set how many jobs each lane runs at once. |

### Queue and follow work

| Command | What it does |
|---|---|
| `lint-brief FILE` | Check a brief without queuing it. |
| `add FILE [--id ID]` | Check and queue a brief. `--replace ID` cancels that job and queues the file instead. |
| `status [ID...]` | Queue, lanes and recent results. With an ID, that job and its review verdict. `--json` for scripts, `--all` for detail, `--providers` for one row per lane (provider, model, free/plan/credit/pay per use/unknown, lane, private repos, run/cap, state). |
| `queue` | Count queued briefs by submitter, repo and lane. |
| `ls` | List jobs in `queue/`, `taken/` and `done/`, plus dropped jobs. |
| `show ID`, `edit ID`, `bump ID [N]` | Read, edit or reprioritise a queued brief. |
| `peek ID [LINES]` | Tail a job's output. |
| `wait ID... [--timeout S]` | Block until the jobs end. |
| `search WORDS` | Search the web (not swarm jobs). |
| `cancel ID --why TEXT` | Stop a job in any state, without requeuing it. |
| `drop ID --why REASON` | Close a queued brief you no longer want. REASON starts with one of `dup-of:ID`, `landed:SHA`, `superseded-by:ID`, `carried-by:ID` (or `carried by ID`), `operator: text`, `void: text` or `rejected:reason`; `drop --help` lists the forms. A dropped id cannot be used again. |

### Land and maintain

| Command | What it does |
|---|---|
| `train [--dry]` | One landing pass: rebase, test, merge what is approved. |
| `land [ID] [--dry]` | Refresh the list of branches ready to land. With an ID: the diff stat of the branch's own changes (its fork point, so a base that moved on shows no deletions), and without `--dry` the branch lands through the merge train when it is reviewed, else one plain line why not. It merges only through the train. |
| `tidy [--dry-run]` | Remove finished worktrees, scratch paths and old logs. |
| `groom [--dry-run]` | Clean the queue: drop dead briefs, merge duplicates. |
| `sync-public` | Publish `main` to the [public copy](#public-copy), if it changed. |
| `deploy [SHA]` | Build and smoke-test a release, then point `current` at it. Default is `main`. |
| `deploy --list`, `deploy --back` | List releases, or return to the previous one. This rolls back swarm itself, not your repos. Your config file stays as it is, unless the older release cannot read it: then the one saved with that release is put back and yours is kept as `<config>.before-back`. |

### Look back

| Command | What it does |
|---|---|
| `fails [--cause C] [--limit N]` | Recent failures with cause and detail. |
| `stats [--window 24h\|7d\|all]` | Settings and their results, as JSON. |
| `sql 'SELECT ...'` | Read-only query on the telemetry database. |
| `trace ASK [--json]` | One ASKS row's jobs, reviews, commit tips, landing state, total tokens/cost/tool calls and queue/run times. `ASK` may be `1084`, `ASKS 1084` or `bf-1084`. |
| `research new QID QUESTION --objective TEXT` | Add one research question and its objective to the research ledger (options `--question`, `--metric`, `--direction max\|min`, `--baseline`). Other actions: `status`, `init`, `relay`, `arms`, `referee`, `score`, `backoff`, `artifacts`. |

### You want to ...

Things people used to do by hand. Each row names a command that already exists.

| You want to ... | Run |
|---|---|
| see the whole swarm on one screen, what is stopped first | `swarm top` (`--json`, `--watch [SECONDS]`) |
| see the job server's disk, load and how old its last reading is | `swarm status` (the `job server:` line; no ssh call). Its alarms also reach `site.coordinator`. |
| land one finished branch through the merge train | `scripts/swarm-land REPO BRANCH --test CMD` (`--dry` retests and merges nothing) |
| see what a ready branch would merge | `swarm land ID --dry` |
| make main live after a merge | `swarm deploy` (undo with `swarm deploy --back`) |
| test a clean install on another machine, from clone to a merged job | `ssh HOST bash -s < scripts/clean-install.sh` (a script plays the model; it removes what it made) |
| check the public copy has no private values | `scripts/export.sh OUTDIR` (needs gitleaks; `SWARM_EXPORT_STRICT=1` requires the private config) |
| apply batched config edits | `swarm restart` (coalesces and drains: running jobs finish, new host starts wait up to `schedule.drain_limit_s`; never `--now`, which kills running jobs) |
| find which outside programs are missing | `swarm doctor` (`--install` installs them) |
| tell owners their READY branches are waiting | `swarm nudge` |
| find out why jobs failed | `swarm fails --submitter YOU` |
| stop a queued brief that nobody needs | `swarm drop ID --why TEXT` |
| queue a brief under a name you can follow | `swarm spawn NAME FILE` |

## Brief format

A brief is a text file. The first two lines are `cwd:` then `lane:`. Optional header lines go directly under `lane:`. The rest is the task.

```text
cwd: /absolute/path/to/repo
lane: any
check: python3 -m pytest -q tests/test_dates.py
One change in this repo, under about 20 minutes: what to do, the one narrow test to run, what to report.
```

- `cwd` must be an existing absolute directory.
- `lane` is `any` or a lane name from your config.
- The task must be at least 20 characters. The whole brief may be up to 64 KiB.
- A queued brief that cannot be parsed moves to `queue-parked/`, with the reason in `STATUS.tsv`.

| Header | Meaning |
|---|---|
| `cwd: DIR` | Repo or directory to work in. Line 1; must be an absolute existing directory. |
| `lane: any\|NAME` | Lane choice. Line 2. |
| `where: host\|sandbox\|sandbox-or-local` | Where to run. `sandbox` needs `run: CMD`, or a lane in `brief.where_without_run_lanes` (`devin` by default; a lane listed in `brief.ignored_lane_pins` runs as any), and a sandbox set up by you. |
| `host_why: TEXT` | Why a `where: host` job must stay on this machine. A pin without a reason may be dropped. |
| `by: NAME` | Who asked. Default: the session that queued it. |
| `run: CMD` | Command to run for a `where: sandbox` job. |
| `collect: PATHS` | Files or paths a sandbox command should collect back. |
| `paths: LIST` | Files the job declares it writes (space or comma separated). Also counts as a declared output and scopes pre-flight. |
| `model: MODEL` | Ask for a specific model, when the lane lists it in `models`. |
| `tier: 0\|1\|2` | Queue tier. 0 first, then 1, then 2. |
| `priority: N` | Higher runs first. Default 5. |
| `pri: N` | Short form of `priority:`. |
| `session: NAME` | Run the brief as an interactive session with that name. The name must match `[a-z0-9][a-z0-9-]*` and not already exist. |
| `keep: yes` | Keep the session up after the job; applies to `session:` jobs. |
| `variant: NAME` | Model variant for this job, when the lane or tool supports one. |
| `speed: NAME` | Use the lane's `<speed>_model` and `<speed>_variant`, or `fast`. |
| `parallel: yes\|no` | `no` runs alone in its repo even if the repo is in `repos.parallel`; `yes` asks for a parallel worktree. |
| `frame: none\|NAME` | `none` turns off the prompt frame; `NAME` picks a frame by name or kind. |
| `consumes: PATH` | Throwaway input a job uses. `swarm tidy` removes it after the consumer is ok. |
| `scratch: PATH` | Throwaway path a job produces. `swarm tidy` removes it after the producer is committed or merged. |
| `check: CMD` | Must exit 0 before the job counts as ok. A check that already fails on the base commit is not blamed on the job: the result row and `swarm show` say plainly that the check failed on the base too. |
| `output: PATH` | An ok job must leave this file. |
| `review: none\|owner` | `none`: queue no automatic review; the branch counts as approved for landing. `owner`: keep the branch for its owner instead of landing it. |
| `worktree: NAME`, `branch: NAME` | Choose the worktree or branch name. |
| `campaign: ID` | Group related briefs. |
| `campaign_from: text` | Written by `swarm add` when it fills `campaign:` from the brief text; not set by hand. A resolver's brief is never auto-filled. |
| `timeout: SECONDS` | Time limit for this job. |
| `after: ID[,ID]` | Start only once those jobs ended ok. |
| `repo: DIR`, `commit: SHA` | For `rv-*` briefs only: review that commit in that repo when the worktree is gone. |
| `privacy: private` | Keep the brief off public and safe lanes and off boxes. |
| `media: music\|video PROMPT` | Make a media file as part of the job; `media.*` settings set the budget and prices. |
| `notify: NAME` | Mailbox or session to wake when the job finishes, overriding `by:` and the submitter. |
| `cache: PATH` | Repo-relative folder to symlink (or copy when not git-ignored) from the main checkout into the job worktree. |
| `preflight: off\|shadow\|enforce` | Override `verify.preflight` for this brief. |

## Files

Swarm keeps state in its checkout. `SWARM_ROOT` overrides the location.

| Path | Holds |
|---|---|
| `queue/`, `taken/`, `done/` | Briefs waiting, running, finished. |
| `work/<id>` | The job's git worktree. |
| `out/` | Job output logs. |
| `STATUS.tsv` | One row per job result. |
| `LANDING.md` | What the last landing passes did. |
| `STUCK.md` | Jobs given up after repeated attempts. |
| `STOP`, `DRAIN` | Flag files: stop the runner, or start no new jobs. |

## Public copy

`swarm sync-public` publishes `main` to `export.remote` as one commit, after the checks below and the copy's own tests. `scripts/export.sh OUTDIR` builds and checks the same copy without publishing it. Both need [gitleaks](https://github.com/gitleaks/gitleaks) on `PATH` and refuse without it. Without `export.remote`, `sync-public` says that nothing is published and exits 0.

Publishing also refuses while `export.private` is empty and your config names no private value of its own: those names are the leak guard. Put at least one word of your own in `export.private`, such as your account, organisation or a private repository name, that must never appear in the public copy. `SWARM_EXPORT_PRIVATE_NAMES` supplies extra words for one run.

The copy is refused for:

- what looks private: a network address, an internal host name, a home path, an e-mail address, the name of a key under `.ssh`, a private key, a login of this machine;
- a file that is never published (`.env` and key files, to-do and ledger notes), a dead link in a page, and any gitleaks finding;
- a value of your config or of a `box.env` file, and each word of `export.private`.

The shape checks have no off switch: no config key lets an address, a path or any other look through. For a false hit, change the text to a documentation value such as `192.0.2.1`, `example.com` or `/home/you`, or keep the file out of the copy by listing it in `scripts/export.private`. A `private value (KEY)` finding is different: when that value of your config may be public, add it to `export.public`. A word in `export.private` stays refused.

A failed run prints its findings, keeps one line for `swarm status` and exits 1. After a refused export, check, review or test it is not retried until `main` or an `export.*` setting changes: until then it prints `not retried: ...` and exits 1. Other failures, such as a push, are retried on every run. After any other fix, delete `mirror.json` in the state folder to run it again.

## Config

The config is JSON at `~/.config/swarm/routing.json`. `SWARM_ROUTING` points at another file, and `CRSS_HOME` at another directory. An installation that only has the older `~/.config/crss/routing.json` keeps using it. Start from [the example](../examples/routing.example.json).

The runner re-reads the file while running. If the live file is broken, it falls back to the newest good `routing.bak-*` backup.

Required sections are `lanes`, `kinds`, `repos` and `schedule`. `schedule` needs only `total`.

### lanes

A lane is one way to run a model: a command line tool plus a model.

| Key | Meaning |
|---|---|
| `tool` | The command line tool, for example `opencode`, `claude` or `devin`. The lane's `bin` names another program. |
| `model` | Model name passed to the tool. Not needed for `grok` or `subq`. |
| `gateway` | Who serves the model. |
| `privacy` | `public`, `safe` or `any`: which repos the lane may see. |
| `cap` | Jobs this lane runs at once. `0` turns it off. |
| `time_limit_s` | Time limit per job. |
| `cost` | A free-text note about what the lane costs. What the swarm goes by is `billing`, with `job_usd` and `daily_usd` as spending limits. |
| `pinned_only` | Only briefs that name the lane may use it. |

### kinds and repos

| Key | Meaning |
|---|---|
| `kinds.build`, `kinds.review`, `kinds.scan` | Lane names, best first, for `swarm ask` and reports. They do not decide which lane takes a job or a review. |
| `repos.workspace` | The directory your repos live in. |
| `repos.public`, `repos.safe`, `repos.private` | Repo names by privacy class. |
| `repos.shared_dirs` | Directories that several jobs may use at once. |
| `repos.shared_inputs` | Per project (repo top-level path): shared file and directory inputs staged once per box group, pristine between members; refused when private on a public lane, secret or escaping links. |
| `repos.parallel` | `true` or a list of repos that may run several jobs at once. They branch from the default branch. |
| `repos.unowned` | Repo names that are never built or landed. |

### review

Optional. Without it, each branch gets one review from any free lane.

| Key | Meaning |
|---|---|
| `count` | `1` or `2`. With `2`, both reviews must say land. |
| `other_model` | `true`: a lane does not review a branch its own model built, or one its model already reviewed. |

### landing

The example config has no `landing` block. Without one, swarm merges only into its own checkout. Add your repos:

```json
"landing": {
  "auto": ["~/workspace/project"],
  "tests": {"project": "python3 -m pytest -q"}
}
```

| Key | Meaning |
|---|---|
| `auto` | Repos whose local main swarm may merge into. |
| `tests` | Test command per repo name or path. Without one, swarm picks tests from the changed files. |
| `pr_only` | Repos that are never merged locally. Branches are prepared for you to open a pull request. |
| `local_auto` | Directories whose repos with no git remote may be merged. |
| `per_tick` | Branches of one repo tested in one landing pass. |
| `pass_budget_s` | Time budget for one pass. |
| `hold` | List of `{repo, owner, until, why}` entries that pause landing. |
| `one_resolver_per_repo` | `true` (default): at most one conflict resolver job at a time per repo; other conflicts wait. `false`: queue one for each conflicting branch. |

### limits and tuning

| Key | Meaning |
|---|---|
| `bounds` | Lane name -> `[lowest, highest]` cap that automatic cap changes keep to. |
| `agent37.big_tree_bytes` | A tracked tree above this size (default 1 GB) ships on a vm box. |
| `tuning.max_attempts` | Attempts before a job is listed in `STUCK.md`. |
| `tuning.default_priority` | Priority when a brief sets none. |
| `tidy.out_days` | Days to keep job logs. |
| `tidy.min_free_pct`, `tidy.work_max_gb` | Disk limits that guide clean-up. |

### Optional settings

Nothing here is needed for a first run. The `site` keys hold the names and paths of your own installation. A setting that is not in your file has the default below, and an empty default means the feature is off. `swarm config` prints the same list with your values, `swarm config WORD` filters it, and `swarm config --check` validates the file. For `lanes.NAME.*`, use the name of your lane.

The prompt texts themselves are in `src/swarm/core/frames.json`. Your own go in the config: `frames.build`, `frames.rv`, `frames.scan` and `frames.plan` replace the `head` and `tail` put around a brief of that type, `frames.deepseek_line` is the line DeepSeek models get, and `frames.templates` adds text for the jobs whose `lanes`, `kinds`, `ids` or `requires` (a phrase in the brief) match.

| Key | Default | Meaning |
|---|---|---|
| `site.notify_cmd` | `[]` | Command that sends an alert to you, as a list; {to}, {kind}, {subject} and {text} are filled in. Empty: alerts go to the log only. |
| `site.session_cli` | `""` | Path of a tool that lists and messages agent sessions. Empty: jobs never message a session. |
| `site.passthrough` | `{}` | Extra `swarm` subcommands that run another program: name -> command list. |
| `site.sender` | `"swarm"` | Name the swarm signs its messages with. |
| `site.session_prefix` | `""` | Prefix your terminal multiplexer puts before session names. |
| `site.adapters_dir` | `""` | Folder with your own tool adapters, one file per tool (docs/ADAPTERS.md). Empty: only the built-in ones. |
| `site.host_name` | `""` | Label for this machine in telemetry. Empty: the host name. |
| `site.job_rules` | `""` | Text added to every job prompt, for example your tool-chain rules. |
| `site.asks_file` | `""` | Path of a Markdown file with your open requests, one table row each (number, date, request, who, state). Empty: not used. |
| `site.asks_file_name` | `"ASKS.md"` | File name of the asks table in the ledger folder when site.asks_file is not set. |
| `site.asks_open_file` | `"ASKS_OPEN.json"` | File in the ledger folder with open asks cached as JSON. Empty: not read. |
| `site.fleet_tasks_file` | `"FLEET_TASKS.md"` | File in the ledger folder with fleet task rows. Empty: not read. |
| `site.gated_words` | `[]` | Regular expressions. A request that matches waits for you: no brief is drafted from it. |
| `site.automated_prefixes` | `[]` | First words of the ids of jobs that nobody waits for, besides the swarm's own; they end silently. |
| `site.todo_file` | `""` | A Markdown list of steps only you can do; a dated entry for `operator` adds its line there. Empty: not used. |
| `site.todo_heading` | `""` | Text of the heading its lines go under. Empty: the first heading. |
| `site.noop_ok_prefixes` | `[]` | Job id prefixes whose jobs may finish without changing a file. |
| `site.launcher` | `"launcher"` | Session that gets questions and blockers. The default name stands for nobody. |
| `site.coordinator` | `"coordinator"` | Session that gets landing and queue reports. The default name stands for nobody. |
| `site.status` | `"swarm-status"` | Name reports are sent under and to. |
| `site.fallback` | `"swarm-status"` | Recipient of a finished job whose asker is unknown. |
| `site.audit` | `"audit"` | Recipient of messages that only need to be on record. |
| `site.org` | `""` | Your GitHub organisation. |
| `site.bus` | `""` | Path of a message-bus command line tool. Empty: no bus messages. |
| `site.owners` | `{}` | Session -> the repos it looks after; it gets their reports and lands them. |
| `site.desks` | `{}` | A session -> the session that reads its mail. |
| `site.base_owners` | `[]` | Sessions that may own a job id by its first word. |
| `site.retired` | `{}` | A session that is gone -> the one that reads its mail. |
| `site.own_sessions` | `[]` | Name prefixes of sessions that are restarted last. |
| `site.priv_reports` | `"~/.swarm/priv_reports"` | Folder for reports that must not enter a repo. |
| `site.rulings` | `"~/.swarm/rulings"` | Folder where a brief that asks for one row per branch leaves its table. |
| `site.workspace_roots` | `[]` | Folders searched for a repo named without a path. |
| `site.private_paths` | `[]` | Path patterns whose briefs stay off public lanes. |
| `site.project_prefixes` | `[]` | Folder prefixes left out of project names in the token report, longest first. |
| `site.usual_places` | `[]` | Folders a job is told to look in instead of searching the whole disk. |
| `site.routing_docs` | `[]` | Documents whose lane table is kept up to date. |
| `site.first_repos` | `[]` | Words on a brief's first line that put it at the front of the queue. |
| `site.first_jobs` | `[]` | Job id prefixes that go to the front of the queue. |
| `site.supply_only` | `{}` | Repo name -> regular expression of the only paths automatic module passes may read. |
| `site.supply_words` | `[]` | Regular expressions of paths automatic module passes skip, besides vendored, test and build files. |
| `site.opencode_key` | `"~/.config/swarm/secrets/opencode.key"` | Key file of the OpenCode lanes. |
| `site.agent37_key` | `"~/.config/swarm/secrets/agent37.key"` | Key file of the Agent37 sandboxes. |
| `site.hamster_secrets` | `"~/.config/swarm/secrets/hamster"` | Folder of the Hamster login files. |
| `site.hamster_instance` | `""` | Hamster instance to use. |
| `site.hamster_org` | `""` | Hamster organisation to use. |
| `site.opencode_db` | `"~/.local/share/opencode/opencode.db"` | OpenCode's own database, read for token counts. |
| `site.token_usage` | `""` | File of token use written by another tool. Empty: not read. |
| `site.meters_file` | `"~/.config/swarm/meters.json"` | File of hand-read quota meters. |
| `site.mailbox_usage` | `""` | File with your Claude plan's use as JSON. Empty: that meter is not read. |
| `site.mailbox_registry` | `""` | File that maps mailboxes to sessions. Empty: none. |
| `site.mergiraf_bin` | `"~/.local/bin/mergiraf"` | Path of mergiraf when it is not on PATH. |
| `site.doctor_cache` | `"~/.cache/swarm-doctor"` | Cache folder of `swarm doctor`. |
| `site.sysstat_dir` | `"/var/log/sysstat"` | Folder of sar files for host load history. Missing: skipped. |
| `site.local_state` | `"~/.local/state"` | Folder of local state a job may not land. |
| `site.ledger` | `""` | Folder of your task ledgers. Empty: the folder above the swarm's. |
| `site.drafts` | `""` | Folder outside git for the drafts a job writes. Empty: one beside the ledgers. |
| `site.repeats` | `""` | File of repeated requests. Empty: none. |
| `site.dup_lint` | `""` | Path of a duplicate-code checker. Empty: none. |
| `site.weekly_limit` | `""` | File with a weekly token limit. Empty: none. |
| `site.box_host` | `""` | SSH target of the job server the load alarm reads. Empty: skipped. |
| `site.box_key` | `""` | SSH key file for it. |
| `site.regress_to` | `""` | Session that gets the regression alarms. Empty: they are printed only. |
| `site.quota_session` | `""` | Session that reads signed-in browser pages for quota. Empty: no browser page request. |
| `ops.addons` | `[]` | Optional housekeeping groups the tick runs: operator (host upkeep, digest, ledgers) and feedback (briefs from user feedback). |
| `ops.duties_off` | `[]` | Names of single tick duties to skip. |
| `ops.brief_tail` | `"Keep the change small and run its check end to end."` | Text added to every brief the tick writes itself. |
| `ops.units` | `[]` | systemd user units the health check keeps running. |
| `ops.watch_sessions` | `[]` | Agent sessions the health check expects to be alive. |
| `ops.service_unit` | `"swarm.service"` | systemd user unit of the runner, for restart and age checks. |
| `ops.apt_upgrade` | `false` | Install security updates with sudo apt-get in the quiet hours. |
| `ops.apt_reboot` | `false` | Reboot when an update asks for it. |
| `ops.session_restart` | `false` | Restart idle agent sessions after a tool update. |
| `ops.restart_protect` | `""` | Regular expression of sessions that are never restarted. Needed for ops.session_restart. |
| `ops.quiet_hours` | `[1, 5]` | Hours (UTC) in which host upkeep may run: from the first up to the last. |
| `ops.digest_hour` | `6` | Hour (UTC) of the daily digest. |
| `ops.deps_refresh` | `[]` | Repos whose lock files get a weekly refresh pull request. |
| `ops.deps_merge` | `false` | Merge a dependency pull request once its checks pass. |
| `ops.deps_footer` | `""` | Text at the end of a dependency pull request, for example a signature. |
| `ops.deps_tests` | `""` | Test command for a dependency refresh. Empty: the repo's landing.tests command. |
| `ops.due_duties` | `[]` | Dated ledger entries the tick may act on, by key. |
| `ops.due_hourly` | `[]` | Of those, the entries that wake their session until they are closed: hourly at first, then at a doubling gap up to 24 h. |
| `ops.companion_repo` | `""` | Repo in the workspace that the tick keeps installed from its main branch. |
| `ops.companion_install` | `[]` | Command that installs the companion repo, run in its checkout. |
| `ops.land_target` | `0` | Merges a day you aim for; 0 shows none and raises no alarm. |
| `ops.ready_max` | `0` | Reviewed branches waiting for two hours before an alarm; 0 is off. |
| `ops.disk_alarm_pct` | `90` | Disk use that raises an alarm. |
| `ops.queue_low_wake` | `[]` | Sessions woken once when fewer than ten briefs were queued for ten minutes. |
| `ops.campaign_hold_s` | `1200` | Seconds a campaign completion notice waits before the same asker is told again; the next notice carries the current totals. |
| `ops.timezone` | `""` | Time zone of the reports, for example Europe/Lisbon. Empty: this machine's own. |
| `tick.daily_usd` | `10` | Dollars a day at which the pay-per-use lanes stop. |
| `tick.promo_usd` | `null` | Dollars a day at which the promo lanes stop. Unset: no limit. |
| `tick.offload_target_pct` | `0` | Share of jobs you aim to run off this machine; 0 shows none. |
| `tick.offload_load` | `-1` | Load above which jobs move to a box. Negative: cores times tick.offload_load_frac. |
| `tick.offload_load_frac` | `0.5` | Share of the cores that counts as loaded when tick.offload_load is negative. |
| `tick.offload_jobs` | `5` | Jobs on this machine above which new ones move to a box. |
| `tick.offload_big_bytes` | `0` | A repo with more tracked bytes than this runs on a box. 0: tuning.heavy_bytes. |
| `tick.offload_heavy_s` | `0` | A job whose earlier run took this many seconds runs on a box. 0: not looked at. |
| `tick.host_floor` | `3` | Jobs that can only run here may still start under high load while fewer than this many run here. |
| `tick.devin_floor` | `3` | Jobs of the devin tool that may still start here under high load. |
| `tick.devin_stop_pct` | `90` | Daily use of a Devin plan, in percent, that stops new paid jobs. |
| `schedule.host_reserve` | `4` | Maximum host slots for host pins and fleet slots for queued host-only or SSH-denied briefs. |
| `schedule.host_jobs` | `-1` | Jobs at a time on this machine. Negative: half the cores. |
| `schedule.host_cpu_pct` | `0` | CPU ceiling of all jobs here together, in percent of one core. 0: half the cores. |
| `schedule.load_stop` | `-1` | Load that stops new starts here. Negative: the number of cores. |
| `schedule.load_resume` | `-1` | Load below which starts resume. Negative: three quarters of the cores. |
| `brief.kind_prefixes` | `{}` | Job id prefixes you use for a kind of work, besides the ids the swarm writes itself: read_only (looks, changes nothing), scan and docs (light box), land (ends in a merge), solo (shares no box) -> list. |
| `brief.where_without_run_lanes` | `["devin"]` | Lanes whose briefs may set where: without also setting run (for a lane that always runs in a sandbox). |
| `brief.ignored_lane_pins` | `[]` | Lanes whose pin runs as any: a brief naming one is taken as lane: any (preferring nothing, never waiting for that lane) and brief writers queue it as any. |
| `tick.meter_lanes` | `[]` | Lanes that need a working quota reading before they get more slots. |
| `tick.never_park` | `[]` | Lanes whose slots are never set to zero for a used-up quota. |
| `quota.target_pct` | `25` | Share of a plan's window its lane aims to use, in percent. |
| `rebalance.live` | `false` | Move slots between lanes. false: only log what it would do to REBALANCE.tsv. |
| `rebalance.ceiling` | `8` | Most slots it gives one lane. |
| `rebalance.band` | `10` | Points of quota use ahead of or behind an even spend that count as even. |
| `rebalance.moves` | `3` | Most slots moved from one lane to another in one pass. |
| `rebalance.reversal_s` | `1800` | Seconds before a move may be undone. |
| `rebalance.stale_s` | `21600` | Age at which a quota reading no longer moves slots. |
| `rebalance.landed_hours` | `24` | Hours over which the share of landed work is compared. |
| `rebalance.idle_s` | `300` | Seconds without a start while work waits before a lane counts as idle. |
| `tick.self_fix` | `false` | Let the swarm write briefs against its own code. |
| `landing.no_merge` | `[]` | Parts of a remote URL whose repos are never merged by the swarm. |
| `landing.lane` | `"any"` | Lane for landing jobs. |
| `landing.parallel_tests` | `1` | Repos whose landing tests run at the same time, and branches of one red-approved stack tested side by side on their own trees. |
| `landing.host_parallel` | `2` | Landing tests that may run on this host at once when boxes are down; the pass already serves repos side by side. |
| `landing.per_tick` | `15` | Branches of one repo tested in one landing pass. |
| `landing.wait_s` | `600` | Seconds swarm-land waits for another landing pass to end. |
| `landing.undo_file` | `"reports/UNDO_BRANCHES.txt"` | List of branches that must never merge, one a line, under the swarm folder or the repo. |
| `landing.behaviour_files` | `[]` | Hook files of the coding agent that may land like any file; a live hook file not listed waits for its owner. A name or the end of a path. |
| `landing.verdict_words` | `[]` | Extra review verdicts recorded as the reviewer wrote them, for example "ship-ok"; "not ship-ok" counts too. They never merge a branch. |
| `landing.trailer` | `""` | Trailer line for merge commits. Empty: none. |
| `landing.requirements_file` | `""` | File a branch that changes code must also update, in repos that keep it, for example REQUIREMENTS.md. A branch without it lands with a note. Empty: not checked. |
| `landing.mergiraf_sha256` | `[]` | Accepted checksums of the mergiraf merge driver. Empty: any. |
| `landing.scan_repos` | `[]` | Repos, by name or path, whose branches may not land with a server address, a login, a key or a value of this file in their added lines. |
| `landing.scan_private_files` | `[]` | Path patterns of files in those repos that you never publish: names from this file may stand there, addresses, logins and keys may not. One without a slash means the top folder. |
| `landing.test_timeout_s` | `1500` | Time limit of one landing test run. |
| `landing.remote_tests_cmd` | `[]` | Command that runs a test command on another machine; {dir} and {cmd} are filled in. Empty: tests run here. |
| `schedule.total` | `4` | Jobs running at once, across all lanes. |
| `schedule.step_s` | `10` | Seconds between two raises of a lane's cap. |
| `schedule.spacing_s` | `1` | Seconds between two starts at one provider. |
| `schedule.limit_s` | `1200` | Longest expected time of the jobs that swarm groom merges into one. |
| `schedule.hard_limit_s` | `2400` | Time limit that no job passes, progress or not. |
| `schedule.progress_window_s` | `300` | A job at its time limit runs on while its last output is newer than this. |
| `schedule.poll_s` | `5` | Seconds between two checks of a running job. |
| `schedule.subq_max_bytes` | `200000` | Longest diff sent to a review tool that has no checkout. |
| `limits.job_mem_max` | `"4G"` | Memory cap of one job on this machine. |
| `quota.go_stop_percent` | `{}` | Used share of a plan window, in percent, at which its lanes stop: {rolling, weekly, monthly}. |
| `quota.go_plan_gateways` | `["go"]` | Gateways whose lanes draw on the flat Go plan quota (its meter and hold). |
| `quota.lane_aliases` | `{"command code": "commandcode", "open design": "opendesign", "go": "go"}` | Probe label aliases for METERS.md and QUOTA_CHROME provider cells: words -> gateway. Config entries add to or replace the defaults. |
| `quota.probes` | `{"prime": ["https://api.primeintellect.ai/api/v1/billing/wallet?limit=1&offset=0", [], "balance"], "vercel": ["https://ai-gateway.vercel.sh/v1/credits", [["5h", "token_pass.window", "used", "limit", "resets_at", 100, 0], ["monthly", "token_pass", "remaining", "granted", "resets_at", -100, 1]], "vercel"], "stencil": ["https://cloud.stencil.so/v1/usage", [["5h", "windows.rolling5h", "usedFraction", null, "resetsAt", 100, 0], ["weekly", "windows.weekly7d", "usedFraction", null, "resetsAt", 100, 0]], "plan"], "go": ["https://opencode.ai/inference/go/v1/usage", [["5h", "usage.rolling", "percent", null, "resetsAt", 1, 0], ["weekly", "usage.weekly", "percent", null, "resetsAt", 1, 0], ["monthly", "usage.monthly", "percent", null, "resetsAt", 1, 0]], "go"], "commandcode": ["https://api.commandcode.ai/alpha/billing/credits", [["5h", "windowLimits.fiveHour", "used", "cap", "resetAt", 100, 0], ["weekly", "windowLimits.weekly", "used", "cap", "resetAt", 100, 0]], "cc"]}` | Quota probe profiles: name -> (url, windows, extra), window = (kind, path, used, cap, reset, scale, need_cap); cap None = already a percent or fraction; extra is balance, vercel, plan, go or cc. Config entries add to or replace the defaults. |
| `archive.keep` | `[]` | Jobs whose branches are never archived. |
| `archive.ledger_files` | `[]` | Files whose edit has to land: a branch that changes one is not archived as a report. |
| `limits.min_free_mem_kb` | `0` | Free memory needed to start a job. 0: a tenth of this machine's memory, at most 4 GB. |
| `limits.surge_load_per_core` | `0.7` | Load per core below which extra jobs may start. |
| `tuning.job_token_cap` | `0` | Tokens after which an OpenCode job is stopped; its work so far is kept. 0: no cap. |
| `tuning.skip_superseded_reviews` | `true` | Skip the review of a commit that a newer one of its branch replaced. |
| `tuning.max_attempts` | `4` | Attempts before a job is listed in STUCK.md. |
| `tuning.rate_attempts` | `4` | Attempts of a job that a provider refused for its rate limit. |
| `tuning.go_max_age_s` | `18000` | Age in seconds at which a quota reading no longer counts. |
| `tuning.meter_retry_s` | `300` | Seconds before a failed quota reading is tried again. |
| `tuning.mem_reserve_kb` | `1000000` | Memory kept free when jobs on this machine get their limits. |
| `tuning.heavy_bytes` | `10000000` | Tracked bytes above which a repo counts as heavy. |
| `tuning.hamster_max` | `26000` | Longest diff, in bytes, that a Hamster lane reviews. |
| `tuning.default_priority` | `5` | Priority of a brief that sets none. |
| `tuning.provider_retry_s` | `60` | Seconds a provider rests after it refused a job. |
| `tuning.after_grace_s` | `120` | Seconds a brief with `after:` waits for a job id that does not exist yet. |
| `tuning.stream_quiet_s` | `20` | Seconds without output after which a finished answer counts as complete. |
| `tuning.stall_work_s` | `300` | Seconds without output before a build counts as stuck. |
| `tuning.stall_review_s` | `900` | Seconds without output before a review counts as stuck. |
| `tuning.token_cap_arm` | `false` | Trial: only half the jobs run with tuning.job_token_cap. |
| `git.commit_name` | `""` | Author name of job commits. Empty: the repo's own git config. |
| `git.commit_email` | `""` | Author address of job commits. Empty: the repo's own git config. |
| `fill.skip_words` | `[]` | Repos and paths whose name contains one of these are never picked for automatic scans. |
| `fill.kinds` | `{}` | Scan texts by name, replacing or adding to the built-in ones. |
| `fill.tail` | `""` | Text added to every automatic scan. |
| `fill.skip` | `["gaps", "docs", "audit", "perf", "edge", "lint", "cover", "docs2", "slim"]` | Scans that `swarm fill` does not queue. |
| `fill.surge` | `["lint", "cover", "docs2", "edge", "perf", "slim"]` | Scans used to fill free slots. |
| `fill.surge_max` | `0` | Most scans and module passes queued by the swarm itself in one tick to fill free slots. 0: none. |
| `fill.swarm_repeat_h` | `6` | Hours before a scan of a repo repeats when only the swarm has changed it: the first repeat after an outside commit, then 24 h, then weekly by the finished passes since the last outside commit. |
| `fill.supply_open` | `6` | Module passes of one repo that may wait or run at a time. |
| `tick.refill_below` | `0` | The tick runs `swarm fill` when fewer briefs than this are queued. 0: never. |
| `refill.enabled` | `false` | Draft new briefs from the asks file when the queue runs low. |
| `refill.low` | `40` | Queued briefs under which it drafts. |
| `refill.full` | `60` | Queued briefs up to which it drafts. |
| `refill.lane` | `"any"` | Lane that drafts them. |
| `feedback.lane` | `"any"` | Lane that drafts briefs from feedback. |
| `groom.auto` | `["file"]` | Upkeep of the queue that changes it: file batches overlapping briefs and rv reviews, fill merges automatic scans of one repo, park sets old briefs aside. Without them it only says what it would do. |
| `groom.batch_n` | `6` | Most jobs merged into one. |
| `groom.park_hours` | `72` | Age at which a waiting brief may be parked. |
| `groom.park_pri` | `8` | A brief of this priority or more urgent is never parked. |
| `groom.park_depth` | `3` | Only a brief that was continued this many times, or is in STUCK.md, is parked. |
| `repos.extra_private` | `[]` | Paths of private repos outside the workspace. |
| `research.id_prefix` | `"resq-"` | Prefix for research brief IDs and their relay, arm and referee templates. |
| `frames.enabled` | `true` | Wrap a brief in the frame of its type. |
| `frames.ab` | `1` | Share of the jobs that get a frame, 0 to 1. Below 1 is a trial that compares the two groups. |
| `frames.off_lanes` | `[]` | Lanes that never get a frame; `lane/kind` (rv, build, scan, plan) turns off one kind only. |
| `frames.build_good` | `false` | Trial: add the line that says what a good build looks like. |
| `frames.context_pack` | `false` | Trial: add a short pack of the files a build will need. |
| `frames.eval_gate` | `false` | Use a prompt text only when `frame_evals.json` has a result for exactly that text. |
| `frames.salts` | `{}` | Trial name -> word that splits its jobs in two groups; a new word makes a new split. |
| `frames.deepseek_line_models` | `["deepseek"]` | Model name parts that get frames.deepseek_line and the context-pack trial. |
| `tidy.out_days` | `14` | Days to keep job logs. |
| `tidy.archive_days` | `190` | Days to keep archived logs. |
| `tidy.roots` | `[]` | Folders besides work/ and out/ in which clean-up may delete the worktrees of finished jobs. |
| `tidy.load_max` | `0` | Load above which clean-up waits. 0: 0.7 per core. |
| `tidy.work_max_gb` | `150` | Most space the worktrees of the jobs may take, in GB. |
| `tidy.min_free_pct` | `15` | No job starts when less than this share of the disk is free and also less than tidy.min_free_gb. |
| `tidy.min_free_gb` | `20` | The second half of that rule, in GB. |
| `tidy.tmp_globs` | `[]` | Extra name patterns in the temp directory that clean-up may delete after a day. "name-*/file": only when that file is inside. The swarm's own are built in. |
| `tidy.tmp_dirs` | `[]` | Folders in the temp directory whose entries clean-up may delete after three days, for example one a tool keeps its scratch files in. |
| `tidy.archive_dirs` | `[]` | Extra folders in the swarm directory whose week-old briefs move to done/. |
| `tidy.idle_tmp_days` | `0` | Delete temp entries and session scratch files unused for this many days, unless open or holding unlanded git work. 0: off. |
| `tidy.box_env` | `""` | The box.env file of a second machine that clean-up also tidies over ssh. Empty: none. |
| `privacy.markers` | `{}` | Extra private words: name -> regular expression. A brief that matches never goes to a public lane. |
| `review.sensitive` | `[]` | Regular expressions. A change with a matching path or changed line keeps a full review; the low-risk shrink does not apply, for example "(^|/)auth/". |
| `review.shrink_low_risk` | `false` | Skip the review of docs-only changes and shorten the review of tiny ones. |
| `review.holdout` | `0.25` | Share of jobs that keep the full review anyway, to compare against. |
| `review.tiny_lines` | `15` | Most changed lines of a tiny change. |
| `review.ask_cmd` | `{}` | Reviewers outside the lanes for `swarm ask`: name -> command list; {file} is the prompt file. |
| `verify.preflight` | `"off"` | Pre-flight checks before a review is queued: off, shadow (record only) or enforce (one repair turn, then hold the review). true means enforce, false off. |
| `verify.preflight_share` | `100` | Percent of eligible jobs that get pre-flight, 0 to 100, chosen by a hash of the base job id so a retry stays in the same arm. |
| `verify.preflight_repos` | `[]` | Repo names that get pre-flight. Empty: all repos. |
| `gateway.url` | `""` | Its local address, for lanes with via_gateway. Empty: off. |
| `gateway.key_file` | `""` | File with its key. |
| `spend.readers` | `{"opencode": {"reader": "go", "gateway": "go", "url": "https://opencode.ai/inference/go/v1/usage", "key": "opencode_key"}, "agent37": {"reader": "agent37", "box_provider": "agent37", "billing_url": "https://api.agent37.com/v1/billing", "usage_url": "https://api.agent37.com/v1/usage", "key": "agent37_key"}, "prime": {"reader": "prime", "gateway": "prime", "url": "https://api.primeintellect.ai/api/v1/billing/wallet?limit=1"}, "hamster": {"reader": "hamster", "gateway": "hamster"}, "zen": {"reader": "zen", "provider": "opencode zen"}}` | Provider spend readers for `swarm costbench`: name -> {reader, gateway or box_provider or provider, url, key}. Reader names are go, agent37, prime, hamster and zen. |
| `spend.no_balance_provider` | `"opencode zen"` | Provider key in telemetry rows whose pay-as-you-go spend is taken from served jobs because it has no balance API. Empty: none. |
| `meter.browser_model` | `""` | Model of the Claude session that reads a lane with meter: browser. Empty: its default. |
| `meter.browser_permission_mode` | `""` | Permission mode of that session. It runs unattended in your own signed-in browser: a mode that asks cannot finish, one that does not ask may do anything there. Empty: its default. |
| `prices.models` | `{}` | Dollars per million tokens: part of a model id -> {in, out, cache}; the longest match counts. A model without a price is shown as unknown. |
| `pulse.targets` | `{}` | Targets shown next to the figures in `swarm pulse`. |
| `pulse.baselines` | `{}` | Earlier figures shown for comparison in `swarm pulse`. |
| `pulse.box_state` | `{"agent37": {"busy": "live/a37_busy", "boxes": ".a37_boxes.json"}}` | Box provider -> files under the swarm folder that say how many boxes are busy and alive, for `swarm pulse`. |
| `pulse.box_budget_usd` | `0` | Monthly box spend target in dollars for the box cost line in `swarm pulse`. 0: the selected provider's spend_month_usd setting, when it has one. |
| `media.base_url` | `""` | Address of the media API (APIMart's request shape). Empty: media jobs are off. |
| `media.key` | `""` | Its key, as env:NAME or file:PATH. |
| `media.default_models` | `{}` | Media model per kind, video and music, each as MODEL or MODEL@VERSION (for video @RESOLUTION). |
| `media.prices` | `{}` | Dollars per unit: model -> price. A model without a price is refused. |
| `media.price_units` | `{}` | What a price is for: model -> second, clip or track. Unset: seconds for video, one track for music. |
| `media.job_usd` | `0` | Most one job may spend on media, in dollars. 0: media jobs are refused. |
| `media.day_usd` | `0` | Most all jobs may spend on media in a day (UTC), in dollars. |
| `spotlight.url` | `""` | Address of a service that shortens long tool output, for lanes with `spotlight`. Empty: off. |
| `spotlight.key` | `""` | Its key file. Empty: the address is a proxy that adds the key. |
| `telemetry.export_names` | `{}` | Provider name in the public export: lane -> name. A lane that is not listed shows its provider. |
| `telemetry.gateway_providers` | `{"zen": "opencode zen", "opencode": "opencode zen", "opencode-go": "opencode go", "claudeapi": "anthropic api"}` | Gateway name of a lane -> provider name shown in reports. |
| `telemetry.provider_gateways` | `{"opencode": "go"}` | Provider name in a cost row -> gateway name of its lanes, for a provider whose row name is not its gateway. |
| `telemetry.lineage_rules` | `[["deepseek-v4.1-flash-astra", "unconfirmed"], ["deepseek-v4.1-flash", "family=deepseek-v4.1-flash"], ["particle-1", "post-trained on DeepSeek V4.1 Flash (Vercel listing)"], ["intellect-4", "likely DeepSeek V4 architecture, unconfirmed"], ["subq-savant", "unconfirmed"], ["swe-2-1-max", "unconfirmed"], ["swe-2-1", "unconfirmed"], ["alias:auto", "unconfirmed"]]` | What is known of a model's lineage: list of [part of the model key, lineage]. The first match counts; otherwise unconfirmed. |
| `telemetry.model_key_rules` | `[["deepseek.*v4(?:\\.\|-\|p)1.*flash.*astra", "deepseek-v4.1-flash-astra"], ["deepseek.*v4(?:\\.\|-\|p)1.*flash", "deepseek-v4.1-flash"], ["subq-savant", "subq-savant-1.4"]]` | Canonical model key rules: list of [regular expression, model key]. The first match counts. |
| `telemetry.study_from` | `""` | First day (YYYY-MM-DD) of the daily token study of site.token_usage. Empty: the first recorded job. |
| `schedule.restart_min_gap_s` | `0` | Seconds between two restarts of the service for new code; `swarm restart --now` ignores it (do not use it for releases). |
| `search.url` | `""` | Address of a web search API for jobs. Empty: off. |
| `search.key` | `""` | Its key, as env:NAME or file:PATH. |
| `sandbox.provider` | `["ssh", "agent37"]` | Box providers to try, in order: a file name in src/swarm/boxes/providers or in sandbox.provider_dir. |
| `sandbox.provider_dir` | `""` | Folder with your own box providers, one Python file each. |
| `sandbox.run_timeout_s` | `1800` | Time limit of a where: sandbox command. |
| `sandbox.group_max` | `3` | Most briefs of one repo that share a box run, 1 to 6. |
| `sandbox.box_wait_s` | `3600` | Seconds a heavy brief waits for a free box before it runs here. |
| `sandbox.cache_dir` | `""` | Directory for cached git bundles. Empty: swarm-snap-cache in your cache directory. |
| `sandbox.host_repo` | `""` | Repo a Devin cloud sandbox is started from, as owner/name. |
| `export.public` | `[]` | Values of this file that may appear in the public copy, for example the name of your public organisation. |
| `export.private` | `[]` | Further words the public copy must not contain. |
| `export.remote` | `""` | Git address of the public copy. Empty: nothing is published. |
| `export.author` | `""` | `Name <address>` on the public commits. Empty: as on the last public commit; the first one gets a neutral name. |
| `export.alert` | `""` | Session that is told when a sync fails. Empty: nobody. |
| `export.test_cmd` | `""` | Shell command that tests the public copy, run in it. Empty: its own test suite. |
| `export.review_cmd` | `[]` | Command that must accept the added lines before they are published; {file} is the list. Empty: the scan alone decides. |
| `sandbox.ssh.host` | `""` | Address of your job server. Empty: none. |
| `sandbox.ssh.port` | `22` | Its SSH port. |
| `sandbox.ssh.key` | `"~/.ssh/id_ed25519"` | Private key that logs in there. |
| `sandbox.ssh.slots` | `1` | Jobs at a time on it. |
| `sandbox.ssh.lease_s` | `10800` | Seconds after which the server takes a job user back. Keep it above the longest job: a job that timed out twice runs with twice its lane's time_limit_s. |
| `sandbox.ssh.deny` | `["secrets"]` | Words in a repo's path or origin address that keep it off the server. Your list replaces the default; [] denies nothing. |
| `sandbox.ssh.admin` | `"swarm"` | Admin user on your job server. |
| `sandbox.ssh.pools` | `["swarm"]` | Lease pools on it: jobs use the first, the checks look at all. |
| `sandbox.ssh.tools` | `""` | Manifest of tools to install on it. |
| `sandbox.ssh.mirror` | `""` | Directory on it that mirrors your repos. Empty: no mirror. |
| `sandbox.ssh.mirror_list` | `""` | File that lists what to mirror. Empty: nothing is sent. |
| `sandbox.docker.runtime` | `"auto"` | Container runtime for local sandboxes: auto (docker, else podman), docker or podman. |
| `sandbox.docker.image` | `"swarm-sandbox:latest"` | Image a local container sandbox starts from (see examples/docker/Dockerfile). |
| `sandbox.docker.slots` | `2` | Jobs at a time in local containers. |
| `sandbox.docker.pids_limit` | `512` | Most processes in one container. |
| `sandbox.docker.memory` | `"4g"` | Memory limit of one container. |
| `sandbox.docker.cpus` | `2` | CPU limit of one container. |
| `sandbox.docker.workspace` | `"/workspace"` | Writable work directory inside the container. |
| `agent37.pool_max` | `4` | Boxes at a time. |
| `agent37.max_uses` | `5` | Jobs after which a box is deleted. |
| `agent37.max_age_s` | `10800` | Age at which a box is deleted. |
| `agent37.box_types` | `{"review": "default", "scan": "default", "docs": "default", "build": "vm"}` | Instance type per kind of job: default, vm or performance. |
| `agent37.resources` | `{"cpu": 2, "memory": 4, "disk": 12}` | Size of a box: cores, GB of memory, GB of disk. |
| `agent37.big_tree_bytes` | `1000000000` | A tracked tree above this size always gets a vm box. |
| `agent37.template` | `"agent37-ubuntu"` | Template of vm and performance boxes. |
| `agent37.default_template` | `"agent37-base"` | Template of default boxes. |
| `agent37.opencode_version` | `"1.19.6"` | opencode version installed on a box whose own is too old. |
| `agent37.idle_timeout_s` | `300` | Seconds of no use after which the provider puts a box to sleep. |
| `agent37.auto_delete_s` | `3600` | Seconds after which the provider deletes a sleeping box. |
| `agent37.reap_idle_s` | `120` | Seconds an unused box is kept when the queue is empty. |
| `agent37.hot_idle_s` | `600` | Seconds an unused box is kept while work is queued. |
| `agent37.sweep_s` | `1800` | Seconds between two looks for boxes no job owns; at least 1800. |
| `agent37.retry_s` | `1800` | Wait after the provider refused a call. |
| `agent37.retry_max_s` | `21600` | Longest such wait; it doubles until then. |
| `agent37.min_balance` | `0.05` | Balance in dollars at which boxes are deleted and no new one is made. |
| `agent37.balance_alert` | `0.1` | Balance in dollars that raises an alert. |
| `agent37.spend_month_usd` | `50` | Spending pace per month that raises an alert. It stops nothing. |
| `agent37.low_use_jobs` | `5` | Fewer box jobs than this in a day raise an alert. |
| `lanes.NAME.bin` | `""` | Program to run. Empty: the tool's usual name on PATH. |
| `lanes.NAME.service_tier` | `""` | Service tier passed to a tool that has one. |
| `lanes.NAME.provider` | `""` | Provider name for reports. Empty: the gateway. |
| `lanes.NAME.billing` | `""` | free, plan (a flat subscription), promo (credit that runs out) or payg (each job costs money). |
| `lanes.NAME.strong` | `false` | Use this lane for a second try after a job changed nothing. |
| `lanes.NAME.reserve` | `false` | Takes only jobs that waited long or failed elsewhere. |
| `lanes.NAME.only` | `""` | rv: this lane takes reviews only; build: no reviews; a comma list of brief types (build, review, scan, plan): only those, plus jobs pinned to the lane. Empty: every type. |
| `lanes.NAME.any` | `true` | false: takes only jobs that name this lane (or a lane in also_takes), never `lane: any`. |
| `lanes.NAME.also_takes` | `[]` | Lanes whose pinned jobs this lane may take too. |
| `lanes.NAME.keep_pins` | `""` | What happens to a job pinned to this lane while it is busy. wait: no other lane takes it for the first ten minutes; always: never, except a sandbox command on a lane that can use boxes. Empty: a lane that is free may take it. |
| `lanes.NAME.defer_to` | `"free"` | Pool that gets a public `lane: any` job first when it has a free lane, from wait_s until the job is 30 minutes old. Default: free (every free lane); empty turns it off; a free lane never defers. |
| `lanes.NAME.brief_max` | `0` | Longest brief in bytes. 0: no limit. |
| `lanes.NAME.spacing_s` | `0` | Least seconds between two starts, when more than the schedule's. |
| `lanes.NAME.stall_s` | `0` | Seconds without output before a job counts as stuck. 0: the default for its type. |
| `lanes.NAME.wait_s` | `0` | Seconds a job waits here before it is left to the pool in defer_to. |
| `lanes.NAME.offload_key` | `false` | Its key may be sent to a rented sandbox. |
| `lanes.NAME.meter` | `""` | How its quota is read: prime, vercel, stencil, go or commandcode; or browser, which starts a Claude session on the signed-in Fireworks page. Empty: by its gateway, when that is one of these names. |
| `lanes.NAME.quota_target` | `0.5` | Share of its plan window to aim for. |
| `lanes.NAME.quota_windows` | `[]` | Quota windows of its plan: rolling, daily, weekly, monthly. |
| `lanes.NAME.free_models` | `[]` | Models of this lane that cost nothing. |
| `lanes.NAME.floor_usd` | `0` | Account balance at which this lane stops. Unset: not checked. |
| `lanes.NAME.label` | `""` | Name used in commit trailers. Empty: the model. |
| `lanes.NAME.plan_usd` | `0` | Price of its subscription, in dollars per plan_period. |
| `lanes.NAME.plan_period` | `""` | What plan_usd pays for: day, week, month or year. |
| `lanes.NAME.plan_renews` | `""` | Next renewal date of its plan, YYYY-MM-DD. Shown in the plan report. |
| `lanes.NAME.daily_usd` | `0` | Dollars a day at which this pay-per-use lane stops. Unset: tick.daily_usd. |
| `lanes.NAME.job_usd` | `0` | Dollars after which a running job is stopped. 0: no limit. |
| `lanes.NAME.base_url` | `""` | Address of an OpenAI-compatible API. Empty: a provider the tool knows itself. |
| `lanes.NAME.key` | `""` | File with its key. |
| `lanes.NAME.native` | `false` | Its address speaks the Anthropic Messages API. |
| `lanes.NAME.via_gateway` | `false` | Send its calls through your own proxy (gateway.url). The lane setting gateway: true turns this on. |
| `lanes.NAME.pool` | `""` | Name shared by lanes that run the same model: a job for one of them may go to another. |
| `lanes.NAME.fallback` | `false` | Leave it out of its pool: it runs only when the others cannot. Without billing it also counts as payg. |
| `lanes.NAME.models` | `[]` | More models a brief may name for it. |
| `lanes.NAME.options` | `{}` | Request options for its model, for example {"reasoningEffort": "high"}. |
| `lanes.NAME.effort` | `"low"` | Thinking effort, for a tool that takes one. Empty: low. |
| `lanes.NAME.limit` | `{}` | Its model's limits, {context, output} in tokens, so that long jobs are compacted in time. |
| `lanes.NAME.tiers` | `{}` | Model per priority: {priority: N, high: {model, body}, normal: [{model, body, fallback_on_429}]}. Jobs of priority N or more use high; an entry without model uses the lane's model. |
| `lanes.NAME.boost` | `{}` | Another model for a while: {model, until, cap, variant}. It ends by itself, or after three provider errors in a row. |
| `lanes.NAME.auto_boost` | `true` | Let a meter read write this lane's timed boost. false: never write one; a pinned lane stays on its model. |
| `lanes.NAME.zdr` | `false` | Ask the provider for zero data retention, where it takes the x-cmd-zdr header. Unset: judged by base_url. |
| `lanes.NAME.light_model` | `""` | Model for reviews, for a tool that runs its own models. |
| `lanes.NAME.trailer` | `""` | Commit trailer of its jobs, Name <address>. Empty: none. |
| `lanes.NAME.trailer_by_model` | `{}` | The same per model, model -> trailer. Its keys are also the models a brief may name. |
| `lanes.NAME.codemode` | `{}` | Trial of another program for a share of its jobs: {bin, share, types}. |
| `lanes.NAME.spotlight` | `{}` | Trial of an OpenCode plugin for a share of its jobs: {share, repos, types}. |
| `lanes.NAME.reset` | `""` | When its budget starts again: daily, weekly:DAY, monthly:DAY or rolling:SECONDS. |
| `lanes.NAME.windows` | `[]` | Quota windows as in quota_windows, or price windows: {days, utc, price_mult}. |
| `lanes.NAME.budget_jobs` | `0` | Jobs it may start before its reset. 0: not counted. |
| `lanes.NAME.meter_url` | `""` | Address that tells what is left of its quota. |
| `lanes.NAME.max_cap` | `0` | Highest cap it may be given, 1 to 8. |
| `lanes.NAME.backlog_offpeak` | `false` | Queue more work for it while its price window is cheap. |
| `lanes.NAME.price_in` | `0.0` | Dollars per million input tokens. |
| `lanes.NAME.price_out` | `0.0` | Dollars per million output tokens. |
| `lanes.NAME.price_cache_read` | `0.0` | Dollars per million cached input tokens. |

## Environment

None is needed for a normal install. A variable wins over the config file.

| Variable | Meaning |
|---|---|
| `SWARM_ROOT` | State folder. Default: the checkout; for an installed wheel, `swarm-factory` in `$XDG_STATE_HOME` or `~/.local/state`. |
| `SWARM_ROUTING`, `CRSS_HOME` | The config file, or the folder that holds it. |
| `SWARM_LEDGER`, `SWARM_WORKSPACE`, `SWARM_DRAFTS` | In place of `site.ledger`, `repos.workspace` and `site.drafts` for the tick. |
| `SWARM_FRAMES` | Folder of prompt frames for jobs with a `frame:` header. |
| `SWARM_SECRETS_DIR` | Folder of key files that lane keys name. Default: `secrets` in the state folder. |
| `SWARM_TZ` | Time zone of the reports, for example `Europe/Paris`. |
| `SWARM_AUTO_BRIEFS_OFF` | `all`, or kinds with commas between: briefs the swarm would write for itself and now does not. |
| `SWARM_SWEEP_DUE` | `kind:repo` names `swarm fill` may queue. Unset: all. |
| `SWARM_CLAUDE_SETTINGS` | Claude settings file the landing pass reads. |
| `SWARM_UV_RUN` | `1`: use the current Python and do not start again through `uv run`. |
| `SWARM_COPY_ACTS` | `1`: a copy that is not deployed may act. For tests whose commands are all fakes. |
| `SWARM_EXPORT_REPO`, `SWARM_EXPORT_REF` | Repo and commit that `scripts/export.sh` exports. |
| `SWARM_EXPORT_STRICT` | `1`: refuse when your config is missing or has an empty `site` block. `swarm sync-public` sets it. |
| `SWARM_EXPORT_PRIVATE_NAMES` | More private names for the export check, with commas between. |
| `SWARM_REQUIRE_EXPORT_GATE` | `1`: the export tests fail, not skip, when gitleaks or git is missing. Also on when `CI` is set. |
| `SWARM_MIRROR_REPO`, `SWARM_MIRROR_REMOTE`, `SWARM_MIRROR_ALERT`, `SWARM_MIRROR_TEST` | The repo to publish, and in place of `export.remote`, `export.alert` and `export.test_cmd`. |
| `MEDIA_BASE_URL`, `MEDIA_KEY_FILE` | Address and key file of the media API. |
| `TOKEN_USAGE_DIR` | In place of `site.token_usage`. |
| `CRSS`, `CRSS_LEDGER` | Paths of the optional session tool and ledger tool. |
| `CRSS_SESSION`, `CRSS_SESSION_NAME` | Set by the session tool: who queued a brief. |
