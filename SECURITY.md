# Security

## Report a problem

Use "Report a vulnerability" on the Security tab of the GitHub repository. It is private. Do not open a public issue for a hole, a leaked key or a leaked address. Say what you saw, the commit and how to repeat it. Never paste a live key.

## What to know before you run it

- Agents run without asking for each step. On this machine they run as your user, and a git worktree is not a sandbox. Queue only repos you trust, or run jobs on [a separate server or box](docs/SANDBOXES.md).
- A lane sends the brief and the repo to its provider. `lanes.NAME.privacy` and `repos.private` decide which lane may see what.
- Keys stay in files or the environment. The config names them as `file:PATH` or `env:NAME`. Job logs are scrubbed of known key shapes, which is a net and not a promise.
- Your addresses, hosts, names and paths belong in `~/.config/swarm/routing.json` and nowhere else. That file is never part of the repository.

## If you publish your own copy

`scripts/export.sh OUTDIR` copies the public files of a commit and refuses the copy if it finds a secret, a key block, an address outside the documentation ranges, a home folder, an e-mail address or any value of your own config. It prints the kind and the line, never the value. It needs [gitleaks](https://github.com/gitleaks/gitleaks). With `SWARM_EXPORT_STRICT=1` it also refuses to run without your config. `swarm sync-public` runs it that way, then the tests, writes what is new to `mirror/changes.md` and checks that part again before it pushes.

If something private was published: change the key or close the address first. Removing it from git history does not take back copies.
