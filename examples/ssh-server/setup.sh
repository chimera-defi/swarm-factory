#!/bin/bash
# Set up a fresh Ubuntu or Debian server to run swarm jobs. Run as root from the directory that holds jobctl:
#   ADMIN_PUBKEY=/root/swarm.pub bash setup.sh
# Safe to run again. Keep your root session open until you have logged in as the admin user.
set -euo pipefail
cd "$(dirname "$0")"

ADMIN_USER=${ADMIN_USER:-swarm}          # the login the swarm uses to lease job users
ADMIN_PUBKEY=${ADMIN_PUBKEY:-}           # public key file; the same key logs in as admin and as job users
JOB_COUNT=${JOB_COUNT:-4}                # job users job1..jobN, uid UID_BASE+n
DESK_USERS=${DESK_USERS:-}               # job users in the long-lived desk pool
UID_BASE=${UID_BASE:-2000}
JOB_MEM=${JOB_MEM:-12G}                  # per job user
JOB_CPU=${JOB_CPU:-400%}
JOB_TASKS=${JOB_TASKS:-2048}
JOB_DISK=${JOB_DISK:-25G}                # size of each job user's own disk image (sparse file)
ALL_MEM=${ALL_MEM:-80%}                  # all login sessions together
MIRROR=${MIRROR:-/srv/swarm-mirror}      # only used if you set up a repo mirror yourself
TOOL_BINS=${TOOL_BINS:-}                 # space-separated programs to copy into /usr/local/bin, e.g. opencode

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[ -f jobctl ] || { echo "jobctl is not in this directory" >&2; exit 1; }
[ -f jobrun ] || { echo "jobrun is not in this directory" >&2; exit 1; }
if [ -z "$ADMIN_PUBKEY" ] || [ ! -r "$ADMIN_PUBKEY" ]; then echo "set ADMIN_PUBKEY to a public key file" >&2; exit 1; fi
ssh-keygen -l -f "$ADMIN_PUBKEY" >/dev/null || { echo "$ADMIN_PUBKEY is not a public key" >&2; exit 1; }
if ! [[ "$ADMIN_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || [[ "$ADMIN_USER" =~ ^(root|job[0-9]+)$ ]]; then echo "bad ADMIN_USER" >&2; exit 1; fi
[[ "$JOB_COUNT" =~ ^[1-9][0-9]*$ ]] || { echo "bad JOB_COUNT" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q openssh-server sudo nftables acl e2fsprogs util-linux procps cron at git curl ca-certificates python3 python3-venv

# admin user: key login, and sudo for jobctl only
id "$ADMIN_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$ADMIN_USER"
home=$(getent passwd "$ADMIN_USER" | cut -d: -f6)
install -d -o "$ADMIN_USER" -g "$(id -gn "$ADMIN_USER")" -m 700 "$home/.ssh"
touch "$home/.ssh/authorized_keys"
grep -qxF "$(cat "$ADMIN_PUBKEY")" "$home/.ssh/authorized_keys" || cat "$ADMIN_PUBKEY" >> "$home/.ssh/authorized_keys"
chown "$ADMIN_USER:$(id -gn "$ADMIN_USER")" "$home/.ssh/authorized_keys"; chmod 600 "$home/.ssh/authorized_keys"
chmod 750 "$home"   # job users cannot read it
echo "$ADMIN_USER ALL=(root) NOPASSWD: /usr/local/sbin/jobctl" > /etc/sudoers.d/jobctl.new
visudo -cf /etc/sudoers.d/jobctl.new >/dev/null
chmod 440 /etc/sudoers.d/jobctl.new; mv /etc/sudoers.d/jobctl.new /etc/sudoers.d/jobctl

# job users
getent group procadm >/dev/null || groupadd --system procadm
getent group jobusers >/dev/null || groupadd --system jobusers
echo "%jobusers ALL=(root) NOPASSWD: /usr/local/sbin/jobctl check *" > /etc/sudoers.d/jobrun.new
visudo -cf /etc/sudoers.d/jobrun.new >/dev/null
chmod 440 /etc/sudoers.d/jobrun.new; mv /etc/sudoers.d/jobrun.new /etc/sudoers.d/jobrun
mkdir -p /jobs /var/lib/jobfs; chmod 755 /jobs; chmod 700 /var/lib/jobfs
JOBS=""
for n in $(seq 1 "$JOB_COUNT"); do
  u=job$n; uid=$((UID_BASE+n)); JOBS="${JOBS:+$JOBS }$u"
  id "$u" >/dev/null 2>&1 || useradd -u "$uid" -U -G jobusers -M -d "/jobs/$u/home" -s /bin/bash "$u"
  [ "$(id -u "$u")" = "$uid" ] || { echo "$u has uid $(id -u "$u"), want $uid" >&2; exit 1; }   # limits and egress rules go by uid
  usermod -G jobusers "$u"; passwd -l "$u" >/dev/null
  systemctl mask "user@$uid.service" >/dev/null 2>&1   # a user manager would run outside the private /tmp
  img=/var/lib/jobfs/$u.img
  [ -e "$img" ] || { truncate -s "$JOB_DISK" "$img"; mkfs.ext4 -q -F -m 0 "$img"; }
  mkdir -p "/jobs/$u"
  # discard: a wiped folder gives its space back to the server; without it the sparse files only ever grow
  sed -i "\\|^$img |d" /etc/fstab; echo "$img /jobs/$u ext4 loop,nosuid,nodev,discard 0 0" >> /etc/fstab
  if mountpoint -q "/jobs/$u"; then mount -o remount "/jobs/$u"; else mount "/jobs/$u"; fi
  chown "root:$u" "/jobs/$u"; chmod 750 "/jobs/$u"   # closed to other jobs whatever the job does to its home
  install -d -o "$u" -g "$u" -m 700 "/jobs/$u/home"
  for d in tmp-inst vartmp-inst; do
    install -d -o root -g root -m 000 "/jobs/$u/$d"
    install -d -o "$u" -g "$u" -m 700 "/jobs/$u/$d/$u"
  done
  mkdir -p "/etc/systemd/system/user-$uid.slice.d"
  printf '[Slice]\nMemoryMax=%s\nMemorySwapMax=0\nCPUQuota=%s\nTasksMax=%s\n' "$JOB_MEM" "$JOB_CPU" "$JOB_TASKS" > "/etc/systemd/system/user-$uid.slice.d/limits.conf"
done

# private /tmp, /var/tmp, /dev/shm per job user (applies to ssh and scp sessions)
list=${JOBS// /,}
# swapped in whole: a job logging in mid-run must never read a file without these lines
ns=/etc/security/namespace.conf
{ sed '/# jobusers$/d' $ns; cat <<EOF
/tmp     /jobs/\$USER/tmp-inst/     user:noinit  ~$list  # jobusers
/var/tmp /jobs/\$USER/vartmp-inst/  user:noinit  ~$list  # jobusers
/dev/shm tmpfs                      tmpfs:noinit ~$list  # jobusers
EOF
} > $ns.new; chmod 644 $ns.new; mv $ns.new $ns
grep -q pam_namespace /etc/pam.d/sshd || echo 'session required pam_namespace.so' >> /etc/pam.d/sshd
if ! grep -q 'pam_umask.so nousergroups umask=077' /etc/pam.d/sshd; then
  sed -i '/pam_umask\.so .*umask=077$/d; /pam_succeed_if\.so quiet user notingroup jobusers$/d' /etc/pam.d/sshd
  cat >> /etc/pam.d/sshd <<'EOF'
session [success=1 default=ignore] pam_succeed_if.so quiet user notingroup jobusers
session optional pam_umask.so nousergroups umask=077
EOF
fi

for src in $TOOL_BINS; do
  install -m 755 "$src" "/usr/local/bin/$(basename "$src")"   # job users cannot read the admin's home
done

# ssh: keys only, no root login; job users log in with a key from a root-owned file; no forwarding
install -m 755 jobrun /usr/local/sbin/jobrun   # before the forced-command key file points at it
: > /etc/ssh/jobkeys
while IFS= read -r key || [ -n "$key" ]; do
  [ -n "$key" ] || continue
  printf 'command="/usr/local/sbin/jobrun" %s\n' "$key" >> /etc/ssh/jobkeys
done < "$ADMIN_PUBKEY"
chmod 644 /etc/ssh/jobkeys
mkdir -p /etc/ssh/sshd_config.d
grep -q '^Include /etc/ssh/sshd_config.d' /etc/ssh/sshd_config || sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config
printf 'PermitRootLogin no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' > /etc/ssh/sshd_config.d/00-jobserver.conf
mkdir -p /run/sshd
{
  # if this server already limits who may log in, add the admin and job users to the list
  if sshd -T 2>/dev/null | grep -q '^allowusers '; then echo "AllowUsers $ADMIN_USER $JOBS"; fi
  cat <<'EOF'
Match Group jobusers
    AuthorizedKeysFile /etc/ssh/jobkeys
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTunnel no
EOF
} > /etc/ssh/sshd_config.d/zz-jobusers.conf
sshd -t

# no cron/at for job users
printf 'root\n%s\n' "$ADMIN_USER" > /etc/cron.allow; cp /etc/cron.allow /etc/at.allow
chmod 644 /etc/cron.allow /etc/at.allow

# other users' processes are invisible
mkdir -p /etc/systemd/system/systemd-logind.service.d
conf=/etc/systemd/system/systemd-logind.service.d/procadm.conf; relogind=
printf '[Service]\nSupplementaryGroups=procadm\n' | cmp -s - $conf || { printf '[Service]\nSupplementaryGroups=procadm\n' > $conf; relogind=1; }
# an overrun stays among the login sessions, so system services keep running
mkdir -p /etc/systemd/system/user.slice.d
printf '[Slice]\nMemoryMax=%s\n' "$ALL_MEM" > /etc/systemd/system/user.slice.d/jobs-total.conf
sed -i '/^proc \/proc /d' /etc/fstab
echo 'proc /proc proc defaults,nosuid,nodev,noexec,hidepid=invisible,gid=procadm 0 0' >> /etc/fstab
mount -o remount,hidepid=invisible,gid=procadm /proc

# egress for job uids: no metadata, private, link-local or mail; public internet stays open
cat > /etc/nftables-jobs.nft <<EOF
table inet jobegress
delete table inet jobegress
table inet jobegress {
  chain out {
    type filter hook output priority -10; policy accept;
    meta skuid != $((UID_BASE+1))-$((UID_BASE+JOB_COUNT)) accept
    oifname "lo" tcp dport 22 reject
    oifname "lo" ip daddr 127.0.0.0/8 accept
    oifname "lo" ip6 daddr ::1 accept
    oifname "lo" reject
    ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4 } reject
    ip6 daddr { fc00::/7, fe80::/10, ff00::/8 } reject
    tcp dport { 25, 465, 587 } reject
  }
}
EOF
cat > /etc/systemd/system/jobegress.service <<'EOF'
[Unit]
Description=Egress rules for job users
After=network-pre.target ufw.service
[Service]
Type=oneshot
ExecStart=/usr/sbin/nft -f /etc/nftables-jobs.nft
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
EOF

git config --system user.name boxjob; git config --system user.email boxjob@localhost   # job homes are wiped, so no per-user git config
cat > /etc/systemd/system/jobctl-reap.service <<'EOF'
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/jobctl reap
EOF
cat > /etc/systemd/system/jobctl-reap.timer <<'EOF'
[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF
printf 'JOB_USERS="%s"\nDESK_USERS="%s"\nMIRROR="%s"\nJOBRUN_STRICT=0\nADMIN_USER="%s"\n' "$JOBS" "$DESK_USERS" "$MIRROR" "$ADMIN_USER" > /etc/jobctl.conf; chmod 644 /etc/jobctl.conf
systemctl daemon-reload
[ -z "$relogind" ] || systemctl restart systemd-logind
systemctl enable --now jobegress.service jobctl-reap.timer
systemctl restart jobegress.service
systemctl try-reload-or-restart ssh
install -m 755 jobctl /usr/local/sbin/jobctl   # last: a user is handed out only once its egress rules and login are in place
echo "done: log in as $ADMIN_USER and run: sudo -n jobctl reap"
