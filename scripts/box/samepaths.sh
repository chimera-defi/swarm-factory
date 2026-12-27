#!/bin/sh
# pam_namespace init script (root, at every job-user session): $1 is the fresh private tmpfs on HOST_HOME, $4 the job user.
# Hands it to the user and links the read-only mirror into it and into the user's home, so HOST_HOME/x and ~/x both read.
# Never fails a login.
[ -r /etc/swarm-samepaths ] || exit 0
. /etc/swarm-samepaths   # HOST_HOME and MIRROR, written by samepaths_install.sh
[ "$1" = "$HOST_HOME" ] || exit 0
chown "$4:$4" "$1"; chmod 700 "$1"
[ -r "$MIRROR/LINKS" ] || exit 0
home=$(getent passwd "$4" | cut -d: -f6)
# as the user: its home is job-controlled, root must not write through anything in it
setpriv --reuid="$4" --regid="$4" --clear-groups sh -c '
[ -r "$3/LINKS" ] || exit 0   # the mirror is closed unless this lease was granted it (jobctl)
while IFS= read -r rel; do
  case "$rel" in ""|/*|*..*) continue ;; esac
  for base in "$2" "$1"; do
    [ -e "$base/$rel" ] || [ -L "$base/$rel" ] || { mkdir -p "$(dirname "$base/$rel")" && ln -s "$3/root/$rel" "$base/$rel"; }
  done
done < "$3/LINKS"
' _ "$home" "$HOST_HOME" "$MIRROR" >/dev/null 2>&1
exit 0
