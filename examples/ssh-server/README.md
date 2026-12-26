# Your own server as a job box

This folder sets up a fresh Ubuntu or Debian server so the swarm can run jobs on it over SSH.
It was derived from the setup we run. This generic version has not been run on a fresh server itself,
so try it on a server you can throw away first.

## What you get

- Job users `job1`..`jobN`, each with its own disk, private `/tmp`, `/var/tmp` and `/dev/shm`,
  and memory, CPU and process limits.
- Other users' processes are hidden. No cron, no SSH forwarding.
- Job users cannot reach private, link-local or cloud metadata addresses, or send mail. The public internet is open.
  Services on the server's own `127.0.0.1` stay reachable (SSH excepted), so run nothing sensitive there.
- A user is wiped before it is handed out and again on release. A timer wipes leases that ran out.
- An admin user that can log in with your key and run `jobctl` with sudo, nothing else.

This separates jobs by Linux user on one shared kernel. It is not a virtual machine.

## Set up

On your machine, make a key without a passphrase (the swarm cannot type one):

    ssh-keygen -t ed25519 -N '' -f ~/.ssh/swarm_box

Copy this folder and `~/.ssh/swarm_box.pub` to the server, then as root:

    ADMIN_PUBKEY=/root/swarm_box.pub JOB_COUNT=4 bash setup.sh

The script turns off password login and root login. Keep your root session open until this works:

    ssh -i ~/.ssh/swarm_box swarm@SERVER 'sudo -n jobctl reap'

Settings are variables at the top of `setup.sh` (admin name, job count, limits, `TOOL_BINS`).
Check you have the disk and memory: each job user may use up to `JOB_DISK` (25G) and `JOB_MEM` (12G).
To run jobs without a download each time, install your agent tool and point `TOOL_BINS` at it.
Projects with a `package.json` also need `node` and `npm` installed.
If the server's DNS resolver has a private address, job users cannot resolve names; use a resolver on
`127.0.0.53` or a public one.

Then add this to your swarm config (see `docs/SANDBOXES.md`):

    "sandbox": {"provider": ["ssh"], "run_timeout_s": 1800,
                "ssh": {"host": "SERVER", "admin": "swarm", "key": "~/.ssh/swarm_box", "slots": 4}}

## The interface the swarm uses

    sudo -n jobctl acquire swarm <lease_s> <hex_token> [mirror]   # prints the job user
    sudo -n jobctl release <user> <hex_token>                     # no-op unless the token holds it
    sudo -n jobctl check <user> <hex_token>                       # exit 0 only while the token holds the user
    sudo -n jobctl wipe <user>                                    # admin override

Exit codes of `acquire`: 2 bad arguments, 3 no free user, 4 egress rules not loaded.

Job users log in through `/usr/local/sbin/jobrun`. By default (rollout mode) it treats the first word of a
command as a lease token only when it is exactly 16 hex digits (the length the swarm generates), checks that
token with `jobctl check`, and runs the rest; any other command runs unchanged so existing tokenless callers
(such as `boxrun` over ssh, git push and rsync on the desk or swarm pools) keep working. That closes the old-box-id
hole for token-carrying sessions while rollout completes.

As the last rollout step, once every caller either carries a lease token or has been moved off tokenless use,
set `JOBRUN_STRICT=1` in the root-owned `/etc/jobctl.conf` (keep mode 644). Strict mode rejects any command
whose first word is not a valid lease token; `setup.sh` writes `JOBRUN_STRICT=0`.

`mirror` opens a read-only copy of chosen repos to that one lease. The scripts that fill the mirror are not
part of this folder; without them the argument does nothing.
