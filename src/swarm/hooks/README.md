# Post-job checks and template versions

## Add a check
Drop one small file in this directory. Every `*.py` other than `__init__.py` is a check, found by listing the directory:

```python
NAME = "my_check"          # key in the job receipt's hooks dict and in `swarm stats`
KINDS = ("build", "review") # telemetry brief types it runs on (build, review, scan, plan)
MEASURE = "what it should predict or reduce, in one sentence"
def check(diff, final_text):
    return "short finding" or None
```

Findings are flag-only: they are recorded on the job receipt (`out/<job>.json`) and never block, change the
prompt or fail a job. A check that raises is recorded as `status: error`. `empty_done` is skipped for briefs whose
no-diff ending is their answer (`config.noop_expected` / `config.report_only`) and for a verdict brief that got its verdict (`config.verdict_answer`).

## Try a template version
Frames in `frames.json` (and entries under top-level `templates` for non-frame slots) can carry `version`,
`measure` and `next` (`head`/`tail`/`version`, optional `share`, `salt`, `append`, `lanes`, `kinds`, `ids`, `requires`).
Jobs split by the configured share (default 50/50) and a salted stable job-id hash (independent of `frames.ab`); the arm recorded on the job (its
`frame` name or `templates` map in the receipt) includes the version, e.g. `build-frame@2` or `job_tail@2`.
Use `append: true` for slots that add a sentence to existing text (job_tail, RV_ASK, rebuild_move). Today's
build/rv/scan/plan frames keep their text and have no `next` while the live frame A/B runs.
Every head/tail text needs a matching `frame_evals.json` row (name, version (an unversioned legacy text is version 1), `swarm.core.prompt.text_sha` of the effective head/tail, and evidence): a `next` candidate may carry
`trial: <salt>, <share>` (`<salt>` without its leading colon; the job hash uses `:<salt>`); a promoted/base text needs an eval or A/B result (`grandfathered` only marks the seeded version-1 base texts). `frames.eval_gate: false` switches the gate off.

## How it is judged
`swarm stats` prints `checks` and `templates` sections from recent job receipts joined to telemetry: jobs,
flagged share, landed share, fix-or-revert within 24 h where `lands` and git history make it available, and
fresh tokens per landed job. Each template row also reports `mature_jobs` (jobs ended 6 h or more ago),
`mature_landed_share` on those, deterministic 95% bootstrap ranges `landed_share_ci95` and
`fresh_tokens_per_landed_job_ci95`, and for each `@2` arm with a `@1` sibling `diff_vs_1` (mature landed-share
difference `@2 - @1` with its `landed_share_ci95`). Keep or revert is decided outside this code, on jobs the change's author did not
pick; hooks cannot edit thresholds, the eval or the measure.
