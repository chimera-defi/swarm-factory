#!/bin/bash
# Run as root on the job server from the directory holding samepaths.sh:  samepaths_install.sh HOST_HOME [JOB_USERS]
# Job users then see the mirrored files at the paths they have on the swarm's own machine, whose home directory is HOST_HOME.
# Idempotent and additive: job users (not the admin) get a private HOST_HOME per ssh session; running sessions, sshd and
# jobctl are not touched. JOB_USERS is a comma list (try one first). Keep an admin login open while running it.
set -euo pipefail
cd "$(dirname "$0")"
host_home=${1:?usage: samepaths_install.sh HOST_HOME [JOB_USERS]}
users=${2:-$(getent group jobusers | cut -d: -f4)}   # run again after adding job users
[ -n "$users" ] || { echo "no job users" >&2; exit 1; }
MIRROR=/srv/swarm-mirror
[ ! -r /etc/jobctl.conf ] || . /etc/jobctl.conf
admin=${ADMIN_USER:-swarm}
install -d -o "$admin" -g "$admin" -m 700 "$MIRROR"   # closed: jobctl opens it to one leased user at a time
install -d -o "$admin" -g "$admin" -m 755 "$MIRROR/root"
printf 'HOST_HOME=%q\nMIRROR=%q\n' "$host_home" "$MIRROR" > /etc/swarm-samepaths; chmod 644 /etc/swarm-samepaths
install -d -m 755 /etc/security/namespace.d
install -m 755 samepaths.sh /etc/security/namespace.d/samepaths.sh
conf=/etc/security/namespace.conf
[ -e $conf.pre-samepaths ] || cp -p $conf $conf.pre-samepaths
sed '/# samepaths$/d' $conf > $conf.new
printf '%s tmpfs tmpfs:mntopts=size=1g:iscript=samepaths.sh ~%s  # samepaths\n' "$host_home" "$users" >> $conf.new
chmod 644 $conf.new; mv $conf.new $conf
echo installed
