"""Read-only local web observatory: JSON snapshot, job detail, SSE events and one self-contained dashboard.
Every state read goes through its owner module; nothing here writes live state."""
from __future__ import annotations
import logging

import argparse
import collections
import contextlib
import http.server
import ipaddress
import json
import os
import pathlib
import re
import signal
import threading
import time
import urllib.parse

from swarm.core import brief as _brief, config as _config, history as _history, paths as _paths, secrets as _secrets
from swarm.core.landing import state as _landing_state

REFRESH_S = 5.0
MIN_REFRESH_S = 5.0
IDLE_S = 60.0
SSE_HEARTBEAT_S = 15.0
STATUS_WINDOW_H = 24
MAX_LOG_BYTES = 16384
RECENT_ROWS = 40
RECENT_JOBS = 80
ID_RE = re.compile(r"[\w.-]+")


def _clean(value):
    return _secrets.scrub("" if value is None else str(value))


def _safe_id(tid):
    return bool(tid) and bool(ID_RE.fullmatch(tid)) and ".." not in tid and tid != "."


def _config_safe():
    try:
        cfg = _config.load()
    except (Exception, SystemExit):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _lane_summary(jobs, cfg, status_rows):
    lanes_cfg = cfg.get("lanes") if isinstance(cfg.get("lanes"), dict) else {}
    running = collections.Counter(j["lane"] or "any" for j in jobs if j["state"] == "running")
    queued = collections.Counter(j["lane"] or "any" for j in jobs if j["state"] == "queued")
    names = set(lanes_cfg) | set(running) | set(queued)
    names |= {j["lane"] for j in jobs if j["lane"] and j["lane"] != "-"}
    names |= {r[1] for r in status_rows if len(r) > 1 and r[1] and r[1] != "-"}
    out = {}
    for name in sorted(names):
        c = _history.counts(status_rows, name)
        spec = lanes_cfg.get(name) if isinstance(lanes_cfg.get(name), dict) else {}
        out[_clean(name)] = {"run": running[name], "cap": spec.get("cap", 0), "queued": queued[name],
                     "ok": c["ok"], "fail": c["fail"], "stop": c["stop"], "requeue": c["requeue"]}
    return out


def _landing_summary(root):
    try:
        rows = _landing_state.train_rows(root)
    except Exception:
        rows = {}
    try:
        ready = _landing_state.ready_rows(root)
    except Exception:
        ready = []
    states = collections.Counter(_clean(v.get("state") or "unknown") if isinstance(v, dict) else "unknown" for v in rows.values())
    return {"total": len(rows), "states": dict(states),
            "ready": sum(1 for c in ready if len(c) > 5 and c[5] == "READY")}


def _disk_summary(root, cfg):
    try:
        work = _history.saved_work_disk(root)
    except Exception:
        work = ""
    try:
        hold = _history.disk_hold(root, cfg.get("tidy") if isinstance(cfg.get("tidy"), dict) else None)
    except Exception:
        hold = ""
    return {"work": _clean(work.split(": top by origin")[0]), "hold": _clean(hold)}


def _brief_header(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(8192)
    except OSError:
        return {}
    return _brief.parse_headers(text)[0]


def _open_jobs(root, now, starts, lanes):
    """Queued and taken briefs; only these small folders have their brief headers read."""
    out = []
    for dirname, state in (("taken", "running"), ("queue", "queued")):
        d = root / dirname
        try:
            paths = sorted(d.glob("*.md")) if d.is_dir() else []
        except OSError:
            paths = []
        for p in paths:
            try:
                st = p.stat()
            except OSError:
                continue
            h = _brief_header(p)
            e = {"id": p.stem, "lane": h.get("lane") or "any", "state": state,
                 "wait": None, "run": None, "by": h.get("by") or None}
            if state == "running":
                e["lane"] = lanes.get(p.stem) or e["lane"]
            if state == "queued":
                e["wait"] = max(0, int(now - st.st_mtime))
            else:
                started = None
                try:
                    started = float((root / "live" / f"{p.stem}.start").read_text().strip())
                except (OSError, ValueError):
                    started = starts.get(p.stem)
                if started:
                    e["wait"] = int(started - st.st_mtime) if started > st.st_mtime else None
                    e["run"] = max(0, int(now - started))
            out.append(e)
    return out


def _done_names(root):
    """Names in done/, counted without opening twenty thousand brief files."""
    try:
        with os.scandir(root / "done") as it:
            names = [e.name for e in it if e.name.endswith(".md")]
    except OSError:
        return []
    return sorted(names)


def _latest_rows(status_rows):
    return {r[2]: r for r in status_rows if len(r) > 3 and r[2] != "-"}


def _recent_events(status_rows):
    recent = []
    for cells in reversed(status_rows[-RECENT_ROWS:]):
        row = _history.parse_line("\t".join(cells))
        if row is None:
            continue
        recent.append({"ts": _clean(row.ts), "job": _clean(row.job_id), "lane": _clean(row.lane),
                       "status": _clean(row.status), "detail": _clean(row.detail),
                       "outcome": _clean(_history.report_outcome(row))})
    return recent


def snapshot(root=None, now=None):
    """One scrubbed, read-only machine picture of a swarm root; missing state comes back empty."""
    root = pathlib.Path(root or _paths.ROOT)
    now = time.time() if now is None else now
    try:
        status_rows = list(_history.status_rows(root, STATUS_WINDOW_H, at=now))
    except Exception:
        status_rows = []
    latest = _latest_rows(status_rows)
    starts, start_lanes = {}, {}
    for row in status_rows:
        if len(row) > 3 and row[3] == "start" and (ep := _history.row_stamp(row)[0]) is not None:
            starts[row[2]], start_lanes[row[2]] = ep, row[1]
    open_jobs = _open_jobs(root, now, starts, start_lanes)
    done_names = _done_names(root)
    lanes_by_id = {tid: r[1] for tid, r in latest.items() if len(r) > 1}
    counts = collections.Counter(j["state"] for j in open_jobs)
    counts["done"] = len(done_names)
    inventory = {j["id"] for j in open_jobs} | {n[:-3] for n in done_names}
    dropped_ids = sorted(tid for tid, r in latest.items() if len(r) > 3 and str(r[3]).startswith("drop") and tid not in inventory)
    counts["dropped"] = len(dropped_ids)

    jobs = list(open_jobs)
    remaining = max(0, RECENT_JOBS - len(jobs))
    order = {row[2]: i for i, row in enumerate(status_rows) if len(row) > 3}
    newest_done = sorted(done_names, key=lambda n: order.get(n[:-3], -1), reverse=True)
    for name in newest_done[:remaining]:
        tid, row = name[:-3], latest.get(name[:-3])
        run = None
        if row and len(row) > 5 and row[5].endswith("s") and row[5][:-1].isdigit():
            run = int(row[5][:-1])
        jobs.append({"id": tid, "lane": lanes_by_id.get(tid) or "any", "state": "done",
                     "wait": None, "run": run, "by": None})
    remaining = max(0, RECENT_JOBS - len(jobs))
    for tid in dropped_ids[:remaining]:
        jobs.append({"id": tid, "lane": lanes_by_id.get(tid) or "any", "state": "dropped",
                     "wait": None, "run": None, "by": None})

    cfg = _config_safe()
    clean_jobs = [{"id": _clean(j.get("id")), "lane": _clean(j.get("lane") or "any"),
                   "state": j.get("state"), "wait": j.get("wait"), "run": j.get("run"),
                   "by": _clean(j.get("by") or "")} for j in jobs[:RECENT_JOBS]]
    return {
        "counts": {"queue": counts["queued"], "taken": counts["running"], "done": counts["done"], "dropped": counts["dropped"]},
        "jobs": clean_jobs,
        "recent": _recent_events(status_rows),
        "lanes": _lane_summary(open_jobs, cfg, status_rows),
        "landing": _landing_summary(root),
        "disk": _disk_summary(root, cfg),
    }


def _log_tail(root, tid, lines):
    out_dir = pathlib.Path(root) / "out"
    if not out_dir.is_dir():
        return {"name": None, "tail": [], "lines": 0}
    try:
        cands = sorted((p for p in out_dir.glob(f"{tid}.*.log")
                        if p.is_file() and p.name.startswith(tid + ".")),
                       key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        cands = []
    if not cands:
        return {"name": None, "tail": [], "lines": 0}
    path = cands[0]
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > MAX_LOG_BYTES:
                fh.seek(size - MAX_LOG_BYTES)
            text = fh.read(MAX_LOG_BYTES).decode("utf-8", "replace")
    except OSError:
        return {"name": _clean(path.name), "tail": [], "lines": 0}
    tail = [_clean(line) for line in text.splitlines()[-max(1, min(int(lines), 400)):]]
    return {"name": _clean(path.name), "tail": tail, "lines": len(tail)}


def job_detail(root, tid, lines=80):
    """Scrubbed header, brief head and latest log tail of one job; rejects any unsafe id."""
    if not _safe_id(str(tid)):
        raise ValueError("invalid job id")
    root = pathlib.Path(root)
    try:
        text = _brief.brief_text(root, tid, limit=65536)
    except Exception:
        text = ""
    headers, body = _brief.parse_headers(text)
    state = "gone"
    for dirname, found in (("taken", "running"), ("queue", "queued"), ("done", "done")):
        if (root / dirname / f"{tid}.md").exists():
            state = found
            break
    if state == "gone":
        try:
            for row in _history.newest_rows(root):
                if row.job_id != tid:
                    continue
                state = "dropped" if row.status.startswith("drop") else "gone"
                break
        except Exception as exc: logging.getLogger(__name__).debug("history row lookup failed: %s", type(exc).__name__)
    return {
        "id": tid,
        "state": state,
        "headers": {str(k): _clean(v) for k, v in headers.items()},
        "body": _clean(body[:2000]),
        "log": _log_tail(root, tid, lines),
    }


def _is_loopback(host):
    host = str(host or "").strip().rstrip(".").lower().split("%", 1)[0]
    if host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback") or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_header_name(value):
    value = str(value or "").strip()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else ""
    if value.count(":") == 1:
        host, port = value.rsplit(":", 1)
        if port.isdigit():
            return host
    return value


def _same_host(a, b):
    a, b = str(a or "").rstrip(".").lower(), str(b or "").rstrip(".").lower()
    if a == b:
        return True
    try:
        return ipaddress.ip_address(a) == ipaddress.ip_address(b)
    except ValueError:
        return False


def _host_allowed(header, configured):
    host = _host_header_name(header)
    return bool(host) and (_is_loopback(host) or _same_host(host, configured))


HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Swarm observatory</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;background:#0d1117;color:#c9d1d9;font:14px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
header{display:flex;justify-content:space-between;align-items:center;padding:14px 20px;border-bottom:1px solid #21262d;background:#010409}
h1{font-size:16px;margin:0;letter-spacing:.08em;text-transform:uppercase;color:#e6edf3}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.1em;color:#8b949e;margin:0 0 10px}
main{padding:18px 20px;display:grid;gap:18px;grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr))}
section{min-width:0;overflow-x:auto;background:#161b22;border:1px solid #21262d;border-radius:8px;padding:14px}
section.wide{grid-column:1/-1}
.funnel{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px}
.stat{background:#0d1117;border:1px solid #21262d;border-radius:6px;padding:10px;text-align:center}
.stat b{display:block;font-size:24px;color:#e6edf3}.q{color:#d29922}.r{color:#58a6ff}.d{color:#3fb950}.x{color:#f85149}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px}
.card{background:#0d1117;border:1px solid #21262d;border-radius:6px;padding:10px}
.card .name{color:#e6edf3;font-weight:600;margin-bottom:6px}
.pill{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;margin:2px 3px 0 0;background:#21262d}
.ok{color:#3fb950}.fail{color:#f85149}.run{color:#58a6ff}.muted{color:#8b949e}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #21262d;vertical-align:top}
th{color:#8b949e;font-size:12px;text-transform:uppercase;letter-spacing:.06em}
tr.job{cursor:pointer}tr.job:hover{background:#1f2630}
pre{margin:8px 0 0;background:#010409;border:1px solid #21262d;border-radius:6px;padding:10px;overflow:auto;max-height:320px;white-space:pre-wrap;word-break:break-word}
@media(max-width:640px){main{padding:12px;gap:12px}td{min-width:5.5em}}
#dot{font-size:12px;color:#8b949e}#dot.live{color:#3fb950}
</style></head><body>
<header><h1>Swarm observatory</h1><span id="dot">connecting</span></header>
<main>
<section><h2>Queue funnel</h2><div class="funnel">
<div class="stat"><b class="q" id="c-q">0</b>queued</div><div class="stat"><b class="r" id="c-r">0</b>running</div>
<div class="stat"><b class="d" id="c-d">0</b>done</div><div class="stat"><b class="x" id="c-x">0</b>dropped</div>
</div></section>
<section><h2>Landing train</h2><div id="landing" class="muted">-</div></section>
<section><h2>Disk</h2><div id="disk" class="muted">-</div></section>
<section class="wide"><h2>Lane health</h2><div id="lanes" class="cards"></div><div id="idle" class="muted"></div></section>
<section class="wide"><h2>Recent jobs</h2><table><thead><tr><th>id</th><th>lane</th><th>state</th><th>run</th><th>wait</th><th>by</th></tr></thead><tbody id="jobs"></tbody></table></section>
<section class="wide"><h2>Recent events</h2><table><thead><tr><th>ts</th><th>job</th><th>lane</th><th>status</th><th>detail</th></tr></thead><tbody id="events"></tbody></table></section>
</main>
<script>
const $=s=>document.getElementById(s);
const esc=v=>String(v==null?"":v).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const secs=v=>v==null?"-":v<90?v+"s":v<5400?Math.round(v/60)+"m":(v/3600).toFixed(1)+"h";
function card(name,l){const cls=l.fail?"fail":l.run?"run":"ok";return `<div class="card" data-lane="${esc(name)}"><div class="name">${esc(name)}</div><div><span class="pill run">run ${l.run}/${l.cap||"-"}</span><span class="pill ok">ok ${l.ok}</span><span class="pill fail">fail ${l.fail}</span><span class="pill">q ${l.queued}</span></div></div>`}
function render(s){
 $("c-q").textContent=s.counts.queue;$("c-r").textContent=s.counts.taken;$("c-d").textContent=s.counts.done;$("c-x").textContent=s.counts.dropped;
 const ld=s.landing||{};const st=Object.entries(ld.states||{}).map(([k,v])=>`<span class="pill">${esc(k)} ${esc(v)}</span>`).join(" ");
 $("landing").innerHTML=`<span class="pill ok">ready ${esc(ld.ready)}</span><span class="pill">train ${esc(ld.total)}</span> ${st}`;
 $("disk").innerHTML=`<div>${esc((s.disk||{}).work)}</div>`+((s.disk||{}).hold?`<div class="fail">${esc(s.disk.hold)}</div>`:"");
 const all=Object.entries(s.lanes||{}),busy=all.filter(([,l])=>l.cap||l.run||l.queued||l.ok||l.fail||l.stop||l.requeue);
 $("lanes").innerHTML=busy.map(([n,l])=>card(n,l)).join("")||'<span class="muted">no lanes in use</span>';
 $("idle").textContent=all.length>busy.length?`${all.length-busy.length} lanes switched off`:"";
 $("jobs").innerHTML=(s.jobs||[]).map(j=>`<tr class="job" data-id="${esc(j.id)}"><td>${esc(j.id)}</td><td>${esc(j.lane)}</td><td>${esc(j.state)}</td><td>${secs(j.run)}</td><td>${secs(j.wait)}</td><td>${esc(j.by)}</td></tr>`).join("")||'<tr><td colspan="6" class="muted">no jobs</td></tr>';
 $("events").innerHTML=(s.recent||[]).map(r=>`<tr><td>${esc(r.ts)}</td><td>${esc(r.job)}</td><td>${esc(r.lane)}</td><td>${esc(r.status)}</td><td>${esc(r.detail)}</td></tr>`).join("")||'<tr><td colspan="5" class="muted">no events</td></tr>';
}
$("jobs").addEventListener("click",async ev=>{const tr=ev.target.closest("tr.job");if(!tr)return;const nx=tr.nextElementSibling;
 if(nx&&nx.classList.contains("detail")){nx.remove();return}
 const d=document.createElement("tr");d.className="detail";d.innerHTML='<td colspan="6"><span class="muted">loading…</span></td>';tr.after(d);
 try{const r=await fetch("/api/job/"+encodeURIComponent(tr.dataset.id));const j=await r.json();
  const hd=Object.entries(j.headers||{}).map(([k,v])=>`${esc(k)}: ${esc(v)}`).join("\\n");
  const tail=(j.log&&j.log.tail||[]).join("\\n");
  d.innerHTML=`<td colspan="6"><div class="muted">state ${esc(j.state)}${j.log&&j.log.name?" · log "+esc(j.log.name):""}</div><pre>${esc(hd)}</pre><pre>${esc(tail||"(no log)")}</pre></td>`;
 }catch(e){d.innerHTML='<td colspan="6" class="fail">failed to load job</td>'}});
function poll(){fetch("/api/snapshot").then(r=>r.json()).then(render).catch(()=>{});}
poll();
try{const es=new EventSource("/api/events");es.addEventListener("snapshot",e=>{render(JSON.parse(e.data));$("dot").textContent="live";$("dot").className="live"});es.onerror=()=>{$("dot").textContent="reconnecting";$("dot").className=""}}catch(e){setInterval(poll,3000)}
</script></body></html>
"""


class SnapshotService:
    """One lazy background snapshot computation shared by every HTTP client."""

    def __init__(self, root, interval_s=REFRESH_S, idle_s=IDLE_S):
        self.root = pathlib.Path(root)
        self.interval_s = max(MIN_REFRESH_S, float(interval_s))
        self.idle_s = float(idle_s)
        self._cond = threading.Condition()
        self._compute_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._clients = 0
        self._last_use = 0.0
        self._computed_at = 0.0
        self._payload = None
        self._version = -1

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def _ensure_thread(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="swarm-ui-snapshot", daemon=True)
            self._thread.start()

    def _touch(self):
        with self._cond:
            self._last_use = time.monotonic()
            self._ensure_thread()
            self._cond.notify_all()

    def _active(self, now):
        return self._clients > 0 or now - self._last_use < self.idle_s

    def _compute_once(self):
        payload = json.dumps(snapshot(self.root), sort_keys=True)
        with self._cond:
            self._computed_at = time.monotonic()
            if payload != self._payload:
                self._payload = payload
                self._version += 1
                self._cond.notify_all()

    def _stale(self):
        return self._payload is None or time.monotonic() - self._computed_at >= self.interval_s

    def ask(self):
        """Current (payload, version), computing at most once across simultaneous callers."""
        self._touch()
        with self._cond:
            stale = self._stale()
        if stale:
            with self._compute_lock:
                with self._cond:
                    stale = self._stale()
                if stale:
                    self._compute_once()
        with self._cond:
            return self._payload, self._version

    @contextlib.contextmanager
    def client(self):
        """One live SSE client; open clients keep the refresher awake without polling."""
        with self._cond:
            self._clients += 1
            self._last_use = time.monotonic()
            self._ensure_thread()
            self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._clients = max(0, self._clients - 1)
                self._cond.notify_all()

    def wait(self, version, timeout):
        with self._cond:
            if self._payload is None or self._version == version:
                self._cond.wait(timeout)
            return self._payload, self._version

    def _run(self):
        while not self._stop.is_set():
            with self._cond:
                while not self._stop.is_set() and not self._active(time.monotonic()):
                    self._cond.wait(timeout=self.idle_s)
                if self._stop.is_set():
                    break
            try:
                with self._compute_lock:
                    with self._cond:
                        due = self._stale()
                    if due:
                        self._compute_once()
            except Exception as exc: logging.getLogger(__name__).debug("ui compute failed: %s", type(exc).__name__)
            with self._cond:
                self._cond.wait(timeout=self.interval_s)

    def close(self):
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2)


class Observatory(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, root, bind_host="127.0.0.1", refresh_s=REFRESH_S, idle_s=IDLE_S):
        super().__init__(addr, handler)
        self.root = pathlib.Path(root)
        self.bind_host = bind_host
        self.stop = threading.Event()
        self.snapshots = SnapshotService(self.root, interval_s=refresh_s, idle_s=idle_s)

    def shutdown(self):
        self.stop.set()
        super().shutdown()

    def server_close(self):
        self.stop.set()
        self.snapshots.close()
        super().server_close()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "swarm-observatory/1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype, extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, sort_keys=True), "application/json; charset=utf-8")

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.close_connection = True
        try:
            with self.server.snapshots.client():
                payload, version = self.server.snapshots.ask()
                while not self.server.stop.is_set():
                    if payload is not None:
                        self.wfile.write(b"event: snapshot\ndata: " + payload.encode("utf-8") + b"\n\n")
                    else:
                        self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    payload, new_version = self.server.snapshots.wait(version, SSE_HEARTBEAT_S)
                    if new_version == version:
                        payload = None
                    else:
                        version = new_version
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not _host_allowed(self.headers.get("Host"), self.server.bind_host):
            self._json(403, {"error": "host not allowed"})
            return
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path)
            if path in ("/", "/index.html"):
                extra = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'"}
                self._send(200, HTML, "text/html; charset=utf-8", extra)
            elif path == "/api/snapshot":
                payload, _version = self.server.snapshots.ask()
                self._send(200, payload or "{}", "application/json; charset=utf-8")
            elif path == "/api/events":
                self._sse()
            elif path.startswith("/api/job/"):
                tid = path[len("/api/job/"):]
                if "/" in tid or not _safe_id(tid):
                    self._json(400, {"error": "invalid job id"})
                else:
                    self._json(200, job_detail(self.server.root, tid))
            else:
                self._json(404, {"error": "not found"})
        except (ValueError, KeyError) as exc:
            self._json(400, {"error": _clean(exc)})
        except Exception as exc:
            self._json(500, {"error": type(exc).__name__})

    def _refuse(self):
        if not _host_allowed(self.headers.get("Host"), self.server.bind_host):
            self._json(403, {"error": "host not allowed"})
        else:
            self._json(405, {"error": "read-only"})

    do_POST = do_PUT = do_DELETE = do_PATCH = _refuse


def serve(root=None, host="127.0.0.1", port=8765, allow_remote=False, refresh_s=REFRESH_S, idle_s=IDLE_S):
    """Bind the observatory; non-loopback hosts are refused unless the caller explicitly allows them."""
    host = host or "127.0.0.1"
    if not allow_remote and not _is_loopback(host):
        raise ValueError(f"refusing non-loopback host {host!r}: pass --host explicitly")
    return Observatory((host, int(port)), Handler, pathlib.Path(root or _paths.ROOT),
                       bind_host=host, refresh_s=refresh_s, idle_s=idle_s)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="swarm ui", description="read-only local web observatory")
    parser.add_argument("--root", default=None, help="swarm state root (default: the live root)")
    parser.add_argument("--host", default=None, help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    host = args.host or "127.0.0.1"
    srv = serve(args.root, host, args.port, allow_remote=args.host is not None)

    def _stop(signum, frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop.set()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
