# Features

Everything Swarm Factory does, by area. "On" means it works with no extra setup. "Optional" means you add a header, run a command or set a config key.

Commands are written as `swarm ...`. Run them as `current/swarm ...` (or `./swarm ...`) from your copy. Config keys are in `~/.config/swarm/routing.json`. Headers are `name: value` lines at the top of a brief. Command names, aliases and flags are defined in `src/swarm/commands/__init__.py`; `swarm <command> --help` lists every flag.

## Queue and briefs

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Text briefs | A job is a short text file with headers and a task. | `swarm add FILE --id NAME` | on |
| Brief check | Checks a brief without queueing it. | `swarm lint-brief FILE` | optional |
| Duplicate refusal | Refuses a second brief with the same repo and task. | automatic on `swarm add` | on |
| Priority | Orders the queue. Default is 5. | header `pri: N` | on |
| Ordering between jobs | A job waits until others have finished. | header `after: ID[,ID]` | optional |
| Per job time limit | Replaces the lane time limit. | header `timeout: SECONDS` | optional |
| Required check | A command that must exit 0 or the job is not ok. | header `check: CMD` | optional |
| Required file | The job must leave this file to be ok. | header `output: PATH` | optional |
| Branch or worktree choice | Names the worktree or branch for the job. | headers `worktree:`, `branch:` | optional |
| Throwaway inputs | Removes files after the job has used them. | headers `consumes:`, `scratch:` | optional |
| Campaigns | Groups jobs, with a combined report and landing plan. | header `campaign: ID`, `swarm campaign ID [--plan]` | optional |
| Undo grooming | Restores the small jobs that grooming combined, if none has started. | `swarm queue-unmerge ID` | optional |
| Edit the queue | Change, reorder, move or remove a job. | `swarm edit`, `bump`, `cancel ID --why ...`, `drop ID --why ...` | optional |
| Look at the queue | Count, list, show and follow jobs. | `swarm status`, `queue`, `ls`, `show`, `peek`, `wait ID` | on |
| Web search | Searches the web through the configured search key. | `swarm search WORDS` | optional |

## Lanes, plans and quota

A lane is one tool plus one model plus one plan.

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Many lanes | Runs different tools and models side by side. | `lanes.<name>`: `tool`, `model`, `gateway`, `privacy`, `cap`, `time_limit_s` | on |
| Lane choice | Any free lane can take the job. | header `lane: any` | on |
| Lane preference | Asks for one lane. Other lanes may still take the job (see below). | header `lane: NAME` | optional |
| Reserved lane | The lane only takes briefs that name it. | `lanes.<name>.pinned_only: true` | optional |
| Review only lane | The lane only takes reviews. | `lanes.<name>.only: "rv"` | optional |
| Model and effort choice | Picks a model, variant or speed for one job. | headers `model:`, `variant:`, `speed:`, `tier:`; lane keys `models`, `variant`, `boost` | optional |
| Plan windows | Knows when each plan's budget resets. | lane keys `pool`, `reset`, `budget_jobs`, `windows` | optional |
| Quota hold | A quota error pauses that provider until its reset. | automatic | on |
| Meters | Reads or sets how much of a plan is used. | `swarm meter`, `swarm quota-pulse`; lane keys `meter_url`, `base_url`, `key` | optional |
| Stop near the limit | Stops using a plan window at a percent you choose. | `quota.go_stop_percent` | optional |
| Lane caps | Sets how many jobs a lane runs at once. | `lanes.<name>.cap`, `swarm caps NAME=N` | on |
| Automatic cap moves | Moves slots between lanes inside limits you set. It only logs what it would do until made live. | `swarm tune`, `bounds`, `rebalance.live: true` | optional |
| Lane health | One real call per lane, and the exact error if it fails. | `swarm doctor [LANE]` | optional |
| Paid spend stop | Stops a paid lane at a daily amount or a low balance. Runs under `swarm tick` or `swarm tune`. | `lanes.<name>.daily_usd`, `floor_usd`, `tick.daily_usd`, `tick.promo_usd` | optional |
| Prompt frames | Adds standard working instructions to prompts, and compares with and without them. | `frames.enabled`, `frames.off_lanes`, header `frame: none` | on |

## Where jobs run

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Own worktree per job | Each job works on its own git branch `lane/<id>-swarm`. | header `cwd:` points at your repo | on |
| Several builds per repo | Builds in one repo run at the same time. Jobs that write the same files wait. | `repos.parallel`, `repos.parallel_max` (4); header `parallel: no` opts out | optional |
| Local container sandbox | Runs jobs in a container on Docker or rootless Podman, with its own filesystem and limits. | `sandbox.provider: ["docker"]`, built `sandbox.docker.image` ([SANDBOXES.md](SANDBOXES.md)) | optional |
| SSH sandbox | Runs jobs on a second machine. | `sandbox.ssh` (`host`, `slots`, `port`, `key`, `deny`) | optional |
| Agent37 sandbox | Runs jobs in rented Agent37 boxes. Needs a key and a balance. | `sandbox.provider` with `"agent37"`, `agent37` section | optional |
| Devin cloud sandbox | Runs jobs in a Devin sandbox through the signed-in `devin` CLI. | `sandbox.provider` with `"devin"`, `sandbox.host_repo` | optional |
| Hamster lane | Runs a model lane and builds in Hamster's delivery sandbox when the lane sets `sandbox: true`. | lane `"tool": "hamster"`; [SANDBOXES.md](SANDBOXES.md) | optional |
| Your own box provider | Runs jobs through one Python file you write. | `sandbox.provider_dir` and its file name in `sandbox.provider` | optional |
| Force sandbox or host | Chooses where one job runs. | header `where: sandbox` or `where: host` | optional |
| Plain command in a sandbox | Runs a command and collects files. | headers `where: sandbox`, `run: CMD`, `collect:`, `paths:` | optional |
| Offload when busy | Sends jobs to a configured sandbox when the host is loaded or the job is heavy. | `tick.offload_load`, `tick.offload_load_frac` (0.5), `tick.offload_jobs` (5) | on once a sandbox is set |
| Host load hold | Stops starting jobs while the host is overloaded; up to `tick.host_floor` (3) jobs that can only run there still start. | `schedule.load_stop`, `load_resume`, `tick.host_floor` | on |

## Review

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Automatic review | A finished build with commits gets a `rv-<id>` review job. | automatic | on |
| Review verdict | A review ends with land, fix or drop. Only land can merge; fix asks for changes and never lands. | automatic | on |
| Review fixes | Commits made by a reviewer that says land are taken into the branch, if they only touch files the build touched. | automatic | on |
| Stale verdicts | If the branch changed after a review, only reviews of the new content count. | header `commit: SHA` on review briefs | on |
| Skip review | The branch is treated as approved. | header `review: none` | optional |
| Second review | Two reviews per branch. Both must say land; after a change, one land on the current content. | `review.count: 2` | optional |
| Another model reviews | A reviewer does not use the model that built the branch. | `review.other_model: true` | optional |
| One off question | Asks one lane a read only question. | `swarm ask FILE --lane scan\|review\|plan` | optional |

## Landing

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Landing pass | Rebases, tests and merges approved branches with a merge commit. It never pushes. | `swarm train` (`--dry` to look) | run by you |
| Auto merge list | Only listed repos are merged. Out of the box this is the swarm's own repo. | `landing.auto` | optional for your repos |
| Local folder auto merge | Also merges repos under these folders that have no remote. | `landing.local_auto` | optional |
| Owner PR | Tests the branch and reports it ready for you to open a pull request. | `landing.pr_only` | optional |
| Tests per repo | Names the test command. Without it, tests are picked from the changed files. | `landing.tests` | on |
| Holds | Blocks merges for one repo until a date. | `landing.hold` (`repo`, `owner`, `until`, `why`) | optional |
| Conflicts | Queues one job to resolve a conflict, then parks the branch. | `landing.one_resolver_per_repo` (true) | on |
| Safe merge refusals | Refuses when your uncommitted files overlap, main moved, or a hold applies. | automatic | on |
| Ready list | Shows which branches are ready. | `swarm land`, `swarm land ID --dry` | optional |
| Landed proof | Checks in git that "landed" jobs really are in main. | `swarm landed-verify [--apply]` | optional |

## Recovery

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Save and continue | A job cut off by time or restart commits its work and is queued again. | automatic | on |
| Crash recovery | Jobs left running after a hard stop are picked up again. | automatic | on |
| Retry elsewhere | A run that did nothing is retried on another lane. | automatic | on |
| Attempt limit | Stops retrying and lists the job as stuck. | `tuning.max_attempts` (4) | on |
| Bad briefs parked | A broken brief is set aside, not run. | automatic | on |
| Dropped work list | Lists dropped jobs and can queue them again. | `swarm drops [--requeue]` | optional |
| Pause and resume | No new starts; running jobs finish. | `swarm drain`, `swarm resume` | optional |
| Safe restart | Restarts the runner for new code without losing jobs. | `swarm restart` | optional |
| Config fallback | A broken routing file falls back to the last good copy. | automatic | on |

## Telemetry and reports

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Job ledger | Every state change is written to a status file and a database. | automatic | on |
| Overview | Speed, cost, load and trouble at a glance. | `swarm pulse`, `now`, `digest` | optional |
| Failures | Why jobs failed, by submitter or cause. | `swarm fails` | optional |
| Statistics | Success by lane and time window. | `swarm stats`, `sql`, `study` | optional |
| Compare settings | Compares lanes with and without a lever such as frames. | `swarm ab LANE LEVER` | optional |
| Token use | Tokens per day and per job. | `swarm tokens` | optional |
| Web page | Queue, lanes and jobs live on a local, read-only page. | `swarm ui` | optional |
| Export | Backfill or export the data. | `swarm telemetry backfill\|export` | optional |
| Feedback | Records what was good or bad about a result. | `swarm feedback` | optional |
| Periodic housekeeping | One pass of all routine work: ready list, stuck jobs, landing step, standing jobs, grooming, clean up. | `swarm tick`; needs a release | optional |
| Standing jobs | Queues useful work when lanes are idle. | queued by `swarm tick`; `fill` section; `tick.auto_briefs_off` turns off `selfcheck` and `fixf` only | optional |

## Clean up

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Worktree removal | A worktree is removed after its branch is merged or dropped. | automatic | on |
| Branch archive | Branches proven to be in main are moved to `refs/archive/`, so they can be restored. | `archive` section | on |
| Old output and disk limits | Removes old logs and worktrees to keep disk free. | `swarm tidy [--dry-run]`; `tidy.out_days` (14), `min_free_pct` (15), `work_max_gb` (150) | optional |
| Queue grooming | Parks old low priority jobs and groups small ones. | `swarm groom`; `groom.auto`, `park_hours` (72), `batch_n` (6) | optional |

## Safety and privacy

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Lane privacy class | A lane marked `public` or `safe` only gets repos you listed. | `lanes.<name>.privacy`, `repos.public`, `repos.safe` | on |
| Private jobs | Keeps one brief off public and safe lanes. | header `privacy: private` | optional |
| Secret refusal | Refuses briefs that contain a literal key or token. | automatic | on |
| Secret in a diff | Fails the job and resets its branch. | automatic | on |
| Log scrubbing | Removes secrets from job logs. Add your own words. | `privacy.redact` | on |
| Repos left alone | Listed repos are never built or landed. | `repos.unowned` | optional |
| Memory limit | Caps memory per job. | `limits.job_mem_max` | optional |
| Sandbox deny list | Keeps sensitive repos off the SSH sandbox. | `sandbox.ssh.deny` | on |
| [Public copy](REFERENCE.md#public-copy) | Publishes `main` to a second repository and refuses it when something private is in it. Needs gitleaks. | `swarm sync-public`, `export.remote` | off |

## Working with agents

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Agent skill | Teaches a coding agent how to brief, check and recover jobs. | `skills/swarm/SKILL.md` | optional |
| Machine readable status | Status as JSON, and waiting on a job. | `swarm status --json`, `swarm wait ID --json` | optional |
| Submitter tag | Records who queued a job, for filtering failures. | header `by:`, `swarm add --by NAME` | optional |

## Releases

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Releases | Runs from a frozen copy, so editing the code does not change the running queue. | `swarm deploy`, `swarm deploy --list` | optional |
| Roll back | Returns to the previous release. | `swarm deploy --back` | optional |

## Extras

| Feature | What it does | How to use it | Default |
|---|---|---|---|
| Media jobs | Makes a music or video file as part of a job, through the APIMart API. Spending is capped at zero until you raise it. | header `media: music PROMPT` or `media: video PROMPT`; `media.key`, `media.job_usd`, `media.day_usd` | optional |

## Choices you can change

These are defaults, not limits.

### Add a second reviewer

```json
"review": {"count": 2}
```

Every finished branch then gets two reviews, `rv-<id>` and `rv2-<id>`. It can merge when both say land. A drop from either one stops it. If the branch changes after its reviews, one fresh review of the new content is enough. Branches reviewed before you switched this on keep their one review.

### Use a different model for review than for build

```json
"review": {"other_model": true}
```

A lane does not take a review when its model built the branch or gave the other review. If no other model is switched on, or the review has waited six hours, any lane may take it, so a review never waits for ever. The two settings work together: `"review": {"count": 2, "other_model": true}`.

To reserve a lane for reviews, set `lanes.<name>.only: "rv"`.

### No review

Header `review: none` on the build brief. The branch counts as approved, so on a repo in `landing.auto` it can merge after tests alone.

### Owner PR instead of auto merge

Move the repo from `landing.auto` to `landing.pr_only`:

```json
"landing": {"auto": [], "pr_only": ["/absolute/path/to/repo"]}
```

The branch is tested and reported ready. Swarm does not push or open the pull request.

### Run jobs in sandboxes instead of on the host

Configure a box (`sandbox.ssh.host` for SSH; `sandbox.provider` for `docker`, `agent37`, `devin` or your own provider file), or a Hamster lane with `"sandbox": true`, then use `where: sandbox` on a brief. To send all of one lane's jobs away, set `lanes.<name>.boxes_only: true`. To offload sooner, lower `tick.offload_jobs` or `tick.offload_load_frac`. To keep one job local, use `where: host`. [SANDBOXES.md](SANDBOXES.md) sets up each one.

### Several build jobs per repo

```json
"repos": {"parallel": ["/absolute/path/to/repo"], "parallel_max": 4}
```

`parallel: true` turns it on for every repo. Keep your other `repos` keys.

### Run the landing pass from a timer

No timer files are included. A cron line is enough (this one needs a release from `swarm deploy`):

```
*/15 * * * * cd /absolute/path/to/swarm-factory && current/swarm train
```

A lock stops two passes running together.

### Job limits

| Limit | Setting | Default |
|---|---|---|
| Jobs in total | `schedule.total` | from your config |
| Jobs per lane | `lanes.<name>.cap` | from your config |
| Jobs on the host | `schedule.host_jobs` | half the CPU cores |
| Stop and resume on load | `schedule.load_stop`, `load_resume` | core count, 3/4 of it. Held jobs show as `start hold: high load` |
| Time per job | `lanes.<name>.time_limit_s`, header `timeout:` | per lane |
| Longest time | `schedule.hard_limit_s` | from your config |
| Memory per job | `limits.job_mem_max` | from your config |
| Attempts | `tuning.max_attempts` | 4 |
| Merges per landing pass | `landing.per_tick`, `landing.pass_budget_s` | 8, 600 s |

### Privacy class per lane

| `privacy` | The lane may get |
|---|---|
| `any` | every repo and brief |
| `safe` or `public` | only repos listed in `repos.public` or `repos.safe`, and no brief marked or detected as private |

The runner treats `safe` and `public` the same way. This is a routing rule, not a sandbox.
