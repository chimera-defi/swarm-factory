---
name: swarm
description: Use when handing work to the swarm queue (builds, reviews, scans, bulk reads), checking on it, or when a session is burning quota on work the queue could do. How to brief it, what costs quota, what to do when a job fails.
---
# Swarm: run work without burning quota
The swarm runs briefs on the model plans in its config, on this machine or in boxes. Use it for bulk or parallel work. If writing the brief and checking the result cost more than the work, do the work yourself.

## Managing the swarm
Part of running a swarm is managing it, and that is an agent's job: keep one managing agent on it as a standard part of the setup. It starts every wake from `swarm top`, which shows the whole swarm on one screen with what is stopped first (`--json` for code, `--watch` to keep it on screen). It clears the stops it can, asks its user about the ones only they can, and then looks at quota, servers, landing and backfill.

## Commands
| To | Run |
|---|---|
| see the whole swarm, stops first | `swarm top` |
| queue a brief | `swarm add FILE --id NAME` |
| see queue, running jobs, landing | `swarm status`, one job: `swarm status ID` |
| see what is slow or costly | `swarm pulse` |
| see how much of each plan is used | `swarm quota-pulse` |
| see why jobs failed | `swarm fails --submitter YOU` |

## A brief that works
```
cwd: /absolute/path/to/repo
lane: any
output: reports/NAME.md
One change, about 20 minutes. What to do, what is known, how to tell it is done, the one narrow test to run.
```
Assume the worker sees only the brief and the committed repo: it may run in a rented box or another sandbox. Name every file and branch it needs. Say if it must not edit. A Hamster delivery sandbox build needs a public repo and brief; do not mark private work public.

## What wastes quota, and what to do instead
1. **Pinning a lane.** Pinned jobs skip balancing: one plan runs dry while others sit idle. Write `lane: any`. Pin only when that lane is the point; browser work runs on non-Devin lanes too (`brief.ignored_lane_pins` makes a Devin pin run as any), and `swarm status` lists the lanes you have.
2. **Work that never lands.** Tokens spent on a finished branch nobody merges are wasted. Land or drop what you have before queueing more. When `swarm status ID` shows `rv=land`, `swarm train` merges approved branches (or leave a timer for it).
3. **Waiting in a session.** Each poll is a paid model turn. Queue the job and do something else. `swarm wait ID --timeout 1800` blocks in one call; run it in the background if your tool can. `swarm add` says whether a message will wake you: that needs a session tool in the config.
4. **Repeating what the queue does.** Finished branches get their review, rebase and retry without you. Check `swarm status ID` before you add another.
5. **Reviews of nothing.** Commit first; a review needs a commit range that exists in the repo named by `cwd:`.
6. **Whole test suites.** Name the narrowest test. The full run belongs to landing.
7. **Strong models for routine work.** Leave the model out of the brief; ask for a strong one only for a final or risky review.
8. **Many small briefs on one repo.** Every job reads the repo again. Put related small fixes in one brief; split only independent work.
9. **`where: host`.** It takes a slot on the machine that runs the swarm. Use it only when a box cannot do the job, and say why with `host_why:`.
10. **Scripts that call a model on a timer.** Routine checks are code. Wake a model only when something must be decided.

## When it goes wrong
- `ok` means the run ended, not that it is right: read the diff and rerun the test before you repeat a claim. Recompute key numbers with your own code before trusting a report.
- A job failed: read `swarm fails`, fix the brief, queue it once more. Do not retry the same text in a loop.
- A provider says 403 or 429: stop, do not switch lanes by hand; the queue backs off and moves the work.
- Something about the swarm is wrong or annoying: `swarm feedback "what happened, job id"`. `swarm feedback` alone lists what is open.

Setup: `docs/AGENT_SETUP.md`. Sandboxes and Hamster: `docs/SANDBOXES.md`. Details: `docs/REFERENCE.md` in the swarm repo; its "You want to ..." table names the command for things people used to do by hand (land a branch, deploy, check the job server, export check, restart). After deploying a batch of merges run one plain `swarm restart`; never pass `--now` for a release, since it kills running jobs, and never restart per merge.
