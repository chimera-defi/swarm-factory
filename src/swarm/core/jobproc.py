"""One job's process tree and systemd scope: memory and CPU sampling, the scope name, OOM detection, start."""
import os, pathlib, re, subprocess, threading

def scope_name(tid):
    return ("swarmjob-" + re.sub(r"[^A-Za-z0-9_-]", "-", tid))[:200]

def scope_oom(unit):
    try: r = subprocess.run(["systemctl", "--user", "show", f"{unit}.scope", "-p", "Result", "--value"], capture_output=True, text=True)
    except OSError: return False
    return r.stdout.strip() == "oom-kill"
def scope_rc(rc, unit):
    return -9 if rc == -15 and unit and scope_oom(unit) else rc

def job_popen(cmd, **kw):
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, **kw)

def _proc_stat(pid):
    with open(f"/proc/{pid}/stat") as fh: return fh.read().rsplit(")", 1)[1].split()
def cgroup_dir(pid):
    try:
        with open(f"/proc/{pid}/cgroup") as fh: lines = fh.read().splitlines()
    except OSError: return None
    for ln in lines:
        if not ln.startswith("0::"): continue
        rel = ln.split("::", 1)[1].strip()
        base = rel.rsplit("/", 1)[-1]
        if base.startswith("swarmjob-") and base.endswith(".scope"):
            path = pathlib.Path("/sys/fs/cgroup") / rel.lstrip("/")
            if path.is_dir(): return path
    return None
def cgroup_stats(path):
    mem = cpu = None
    for ln in (pathlib.Path(path) / "memory.stat").read_text().splitlines():
        k, _, v = ln.partition(" ")
        if k == "anon": mem = int(v) // 1024; break
    for ln in (pathlib.Path(path) / "cpu.stat").read_text().splitlines():
        k, _, v = ln.partition(" ")
        if k == "usage_usec": cpu = int(v) / 1_000_000; break
    if mem is None or cpu is None: raise ValueError("cgroup counters missing")
    return mem, cpu
def cgroup_oom_kills(path):
    """Processes the kernel killed in this scope at its memory cap."""
    try: return next((int(ln.split()[1]) for ln in (pathlib.Path(path) / "memory.events").read_text().splitlines() if ln.startswith("oom_kill ")), 0)
    except (OSError, ValueError, IndexError): return 0
def tree_stats(pid, cgroup=None):
    try:
        if cgroup is None: cgroup = cgroup_dir(pid)
        if cgroup is not None: return cgroup_stats(cgroup)
    except (OSError, ValueError): pass
    kids = {}
    for d in os.listdir("/proc"):
        if not d.isdigit(): continue
        try: kids.setdefault(int(_proc_stat(d)[1]), []).append(int(d))
        except (OSError, IndexError, ValueError): pass
    todo, live_ = [pid], set()
    while todo:
        q = todo.pop()
        if q in live_: continue
        live_.add(q); todo.extend(kids.get(q, ()))
    rss, cpu = 0, 0
    for q in live_:
        try:
            f = _proc_stat(q)
            with open(f"/proc/{q}/statm") as fh: rss += int(fh.read().split()[1]) * PAGE_KB
            cpu += sum(map(int, f[11:15]))
        except (OSError, IndexError, ValueError): pass
    return rss, cpu / CLK_TCK
PAGE_KB, CLK_TCK = os.sysconf("SC_PAGE_SIZE") // 1024, os.sysconf("SC_CLK_TCK")
class ResSampler(threading.Thread):
    def __init__(self, pid, every=1.0):
        super().__init__(daemon=True, name=f"res-{pid}")
        self.pid, self.every, self.mem_kb, self.cpu_s, self.oom = pid, every, 0, 0.0, 0
        self._done = threading.Event()
    def run(self):
        while True:
            cg = cgroup_dir(self.pid); rss, cpu = tree_stats(self.pid, cg)
            if cg: self.oom = max(self.oom, cgroup_oom_kills(cg))
            self.mem_kb, self.cpu_s = max(self.mem_kb, rss), max(self.cpu_s, cpu)
            if not os.path.exists(f"/proc/{self.pid}") or self._done.wait(self.every): break
    def stop(self):
        self._done.set(); self.join(timeout=5)
