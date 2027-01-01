# Sent over ssh by swarm tidy to the second machine: old job leftovers, unused docker layers, free blocks of the job images.
free() { df -Pm / | awk 'NR==2{print $4}'; }
before=$(free)
sudo -n find /tmp -mindepth 1 -maxdepth 1 \( -name 'fx-job-*' -o -name 'job-fx-job-*' -o -name 'pytest-of-*' \) -mtime +1 \
  -exec sh -c 'for d; do [ -n "$(find "$d" -mtime -1 -print -quit)" ] || rm -rf -- "$d"; done' sh {} +
docker image prune -f >/dev/null 2>&1
docker builder prune -f >/dev/null 2>&1
for m in /jobs/job*; do sudo -n fstrim "$m" 2>/dev/null; done
after=$(free)
echo "box: $(( (after - before) / 1024 )) GB freed, $(( after / 1024 )) GB free"
