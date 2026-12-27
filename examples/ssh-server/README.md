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

    ssh-keygen -t ed25519 -N '' -f ~/.ssh/example_key

Copy this folder and `~/.ssh/example_key.pub` to the server, then as root:

    ADMIN_PUBKEY=/root/example_key.pub JOB_COUNT=4 bash setup.sh

The script turns off password login and root login. Keep your root session open until this works:

    ssh -i ~/.ssh/example_key swarm@SERVER 'sudo -n jobctl reap'

Settings are variables at the top of `setup.sh` (admin name, job count, limits, `TOOL_BINS`).
Check you have the disk and memory: each job user may use up to `JOB_DISK` (25G) and `JOB_MEM` (12G).
To run jobs without a download each time, install your agent tool and point `TOOL_BINS` at it.
Projects with a `package.json` also need `node` and `npm` installed.
If the server's DNS resolver has a private address, job users cannot resolve names; use a resolver on
`127.0.0.53` or a public one.

Then add this to your swarm config (see `docs/SANDBOXES.md`):

    "sandbox": {"provider": ["ssh"], "run_timeout_s": 1800,
                "ssh": {"host": "SERVER", "admin": "swarm", "key": "~/.ssh/example_key", "slots": 4}}

## The interface the swarm uses

    sudo -n jobctl acquire swarm <lease_s> <hex_token> [mirror]   # prints the job user
    sudo -n jobctl release <user> <hex_token>                     # no-op unless the token holds it
    sudo -n jobctl check <user> <hex_token>                       # exit 0 only while the token holds the user
    sudo -n jobctl wipe <user>                                    # admin override

Exit codes of `acquire`: 2 bad arguments, 3 no free user, 4 egress rules not loaded.

Job users log in through `/usr/local/sbin/jobrun`. When the first word of a command is a lease token (exactly 16 hex
digits, as the swarm sends), it runs the rest only while that token holds the user. Other commands run unchanged, so git
push and rsync from your own scripts work. Set `JOBRUN_STRICT=1` in `/etc/jobctl.conf` (root-owned, mode 644) to
refuse commands without a valid token.

`mirror` opens a read-only copy of chosen repos to that one lease. To fill it, set `sandbox.ssh.mirror` and
`sandbox.ssh.mirror_list` (see `docs/SANDBOXES.md`).
