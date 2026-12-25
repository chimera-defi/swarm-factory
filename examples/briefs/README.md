# Sample briefs

Copy one, set `cwd` to your repo, then run `current/swarm lint-brief FILE` and `current/swarm add FILE`.

| Brief | Shows |
|---|---|
| [fix-a-bug.md](fix-a-bug.md) | A failing test first, then the fix. `check:` must exit 0 before the job counts as ok. |
| [then-document-it.md](then-document-it.md) | `after:` waits until the first job ended ok. `review: none` skips the review for a small text change, so the branch counts as approved. |
| [find-slow-tests.md](find-slow-tests.md) | A report instead of a code change. `output:` names the file the job must leave. |
