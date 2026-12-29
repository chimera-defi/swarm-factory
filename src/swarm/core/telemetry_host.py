"""Read-only sysstat/sar history of this machine into host_meter rows (load, cpu, memory, disk and job slot use)."""
import datetime as dt, pathlib, re, socket, subprocess

from swarm.core import config as _config, settings as _settings

COLS = ("host", "ts", "load1", "load5", "load15", "cpu_pct", "mem_pct", "disk_pct", "disk_io_pct", "slots_used", "source")


def _iso(t): return t.strftime("%Y-%m-%dT%H:%MZ")


def _stamp(text, date):
    m = re.match(r"^\s*(\d{1,2}):(\d{2}):(\d{2})(?:\s*([AP]M))?", text, re.I)
    if not m or date is None: return None
    h, mi, s = int(m[1]), int(m[2]), int(m[3])
    if m[4]:
        h = h % 12 + (12 if m[4].upper() == "PM" else 0)
    try: return _iso(dt.datetime(date.year, date.month, date.day, h, mi, s, tzinfo=dt.timezone.utc))
    except ValueError: return None


def _num(v):
    try: return float(v)
    except (TypeError, ValueError): return None


def parse_sar(text, day=None):
    """{ts: dict(load1, load5, load15, cpu_pct, mem_pct, disk_pct, disk_io_pct)} from sar -q/-u/-r/-d/-F text; None for absent columns."""
    out, cols, date = {}, [], day
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or "LINUX RESTART" in line: continue
        low = line.lower()
        dm = re.search(r"\b(\d{2})/(\d{2})/(\d{4})\b", line)
        if dm and low.startswith("linux"):
            try: date = dt.date(int(dm[3]), int(dm[1]), int(dm[2]))
            except ValueError: date = None
        tm = re.match(r"^\s*(\d{1,2}:\d{2}:\d{2}(?:\s*[AP]M)?)\s+(.*)$", line, re.I)
        toks = [t.lower() for t in (tm[2] if tm else line).split()]
        if any(t in ("ldavg-1", "%memused", "%idle", "%util", "%fsused", "use%", "%usr") for t in toks):
            cols = toks; continue
        if not cols or not date or not tm: continue
        ts = _stamp(tm[1], date)
        if not ts: continue
        vals = tm[2].split()
        if len(vals) == len(cols) + 1: vals = vals[1:]
        if len(vals) != len(cols): continue
        d = dict(zip(cols, vals))
        label = vals[0] if cols and cols[0] in ("cpu", "dev", "filesystem", "iface") else None
        if cols and cols[0] == "cpu" and label not in (None, "all"): continue
        rec = out.setdefault(ts, dict(load1=None, load5=None, load15=None, cpu_pct=None, mem_pct=None, disk_pct=None, disk_io_pct=None))
        for k, col in (("load1", "ldavg-1"), ("load5", "ldavg-5"), ("load15", "ldavg-15")):
            if (v := _num(d.get(col))) is not None: rec[k] = v
        if (v := _num(d.get("%memused"))) is not None: rec["mem_pct"] = v
        if (v := _num(d.get("%idle"))) is not None: rec["cpu_pct"] = max(0.0, 100.0 - v)
        if (v := _num(d.get("%util"))) is not None: rec["disk_io_pct"] = v if rec["disk_io_pct"] is None else max(rec["disk_io_pct"], v)
        fs = _num(d.get("%fsused")) if "%fsused" in d else _num(d.get("use%"))
        if fs is not None: rec["disk_pct"] = fs if rec["disk_pct"] is None else max(rec["disk_pct"], fs)
    return out


def _day_of(path, now):
    m = re.fullmatch(r"sa(\d{2})", path.name)
    if not m: return None
    day = int(m[1])
    try: d = now.date().replace(day=day)
    except ValueError: return None
    if d > now.date() + dt.timedelta(days=1): d = (d.replace(day=1) - dt.timedelta(days=1)).replace(day=min(day, 28))
    return d


def slots_at(con, ts):
    """Running job rows at ts from the jobs table, or None when the table is empty/unreadable (unknown, never 0)."""
    try:
        if not con.execute("SELECT 1 FROM jobs LIMIT 1").fetchone(): return None
        return con.execute("SELECT count(*) FROM jobs WHERE started IS NOT NULL AND started<=? AND ended IS NOT NULL AND ended>?", (ts, ts)).fetchone()[0]
    except Exception: return None


def _run_sar(path, runner=None):
    cmd = ["sar", "-f", str(path), "-q", "-u", "-r", "-d"]
    def one(args):
        try:
            r = runner(args) if runner else subprocess.run(args, capture_output=True, text=True, timeout=60)
            return r if isinstance(r, str) else (getattr(r, "stdout", "") or "")
        except (OSError, subprocess.SubprocessError): return ""
    text = one(cmd)
    if not text: return ""
    return text + "\n" + one(["sar", "-f", str(path), "-F"])


def ingest(con, root=None, now=None, sar_dir=None, host=None, runner=None):
    """Read-only ingest of sar files in sar_dir into host_meter; returns rows inserted (0 when sar/files are absent)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    host = host or _settings.get("site.host_name") or socket.gethostname()
    if now.tzinfo is None: now = now.replace(tzinfo=dt.timezone.utc)
    d = pathlib.Path(sar_dir or _config.site_path("sysstat_dir") or "/var/log/sysstat")
    if not d.is_dir(): return 0
    try: max_ts = con.execute("SELECT max(ts) FROM host_meter WHERE host=?", (host,)).fetchone()[0]
    except Exception: max_ts = None
    rows = []
    for p in sorted(d.glob("sa[0-9][0-9]")):
        if not p.is_file(): continue
        day = _day_of(p, now)
        if max_ts and day and max_ts[:10] > day.isoformat(): continue
        samples = parse_sar(_run_sar(p, runner), day)
        for ts, s in sorted(samples.items()):
            rows.append((host, ts, s["load1"], s["load5"], s["load15"], s["cpu_pct"], s["mem_pct"], s["disk_pct"], s["disk_io_pct"], slots_at(con, ts), "sar:" + p.name))
    n = 0
    for row in rows:
        cur = con.execute(f"INSERT OR IGNORE INTO host_meter ({', '.join(COLS)}) VALUES ({','.join('?' * len(COLS))})", row)
        n += cur.rowcount
    return n
