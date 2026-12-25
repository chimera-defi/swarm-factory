"""Per-job and per-day dollar caps and host broker for paid media jobs."""
import base64
import fcntl
import hashlib
import http.client
import json
import os
import pathlib
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

from swarm.core import config as core_config
from swarm.core import paths as _paths
from swarm.core import secrets as core_secrets
from swarm.core.paths import CODE, ROOT

_ROUTING_FILE = "routing" + ".json"
_SOURCE_ROUTING = _ROUTING_FILE
ROUTING_PATH = pathlib.Path(os.environ.get("SWARM_ROUTING") or pathlib.Path(os.environ.get("CRSS_HOME") or "~/.config/crss").expanduser() / _ROUTING_FILE)
PRICES_PATH = CODE / "media_prices.tsv"
LEDGER_HEADER = "ts\tday\tjob\tkey\tmodel\tunits\tusd\tstate\ttask"
LEDGER_COLS = tuple(LEDGER_HEADER.split("\t"))
BASE = os.environ.get("MEDIA_BASE_URL", "https://api.apimart.ai")
DEFAULT_MODEL = {"music": "flowmusic", "video": "seedance-2.5"}
DEFAULT_SECONDS = {"music": 10, "video": 5}
EXT = {"music": ".wav", "video": ".mp4"}


class Refused(Exception): pass


class MediaError(RuntimeError): pass


class Transient(RuntimeError): pass


def _num(v, what):
    try: d = Decimal(str(v))
    except InvalidOperation: d = None
    if isinstance(v, bool) or d is None or not d.is_finite() or d < 0:
        raise Refused(f"{what} is not a non-negative number: {v!r}")
    return d


def _lines(path, label):
    p = pathlib.Path(path)
    try: return p.read_text().splitlines()
    except FileNotFoundError: return None
    except OSError as e: raise Refused(f"{label} unreadable: {e}")


def price_table(path=None):
    """{model: {unit, usd, source, date}} from media_prices.tsv; UNKNOWN/blank prices are listed but not priced. Malformed rows refuse."""
    lines = _lines(PRICES_PATH if path is None else path, "media_prices.tsv")
    if lines is None: return {}
    rows = {}
    for i, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"): continue
        cols = [c.strip() for c in line.split("\t")]
        if i == 1 and cols[:2] == ["model", "unit"]: continue
        if len(cols) < 3 or not cols[0]: raise Refused(f"media_prices.tsv row {i} needs model, unit, usd")
        model, unit, usd = cols[:3]
        source = cols[3] if len(cols) > 3 else ""
        date = cols[4] if len(cols) > 4 else ""
        if usd.upper() in ("", "UNKNOWN", "-", "?"):
            rows[model] = {"unit": unit, "usd": None, "source": source or "UNKNOWN", "date": date}
        else:
            rows[model] = {"unit": unit, "usd": str(_num(usd, f"media_prices.tsv row {i} usd")), "source": source or "media_prices.tsv", "date": date}
    return rows


def _routing_load(path):
    return core_config.load(path, strict=False)


routing_load = _routing_load
secret_value = core_secrets.file_value


class _RoutingCompat:

    """Compatibility facade for the old `routing` attribute: PATH and load forward to this module's hooks."""
    PATH = property(lambda s: ROUTING_PATH, lambda s, v: globals().__setitem__("ROUTING_PATH", v))
    load = property(lambda s: routing_load, lambda s, v: globals().__setitem__("routing_load", v))
    secret_value = property(lambda s: secret_value, lambda s, v: globals().__setitem__("secret_value", v))


routing = _RoutingCompat()


def config(path=None, routing_load_fn=None):
    loader = routing_load if routing_load_fn is None else routing_load_fn
    p = pathlib.Path(path) if path is not None else pathlib.Path(ROUTING_PATH)
    try: raw = loader(p)
    except (OSError, ValueError, SystemExit) as e: raise Refused(f"no readable routing config: {e}")
    conf = raw.get("media") if isinstance(raw, dict) else None
    if conf is None: conf = {}
    if not isinstance(conf, dict): raise Refused("media config is not an object")
    conf = dict(conf)
    table = price_table()
    prices, sources, units = {}, {}, {}
    for m, r in table.items():
        sources[m] = r["source"]
        units[m] = r["unit"]
        if r["usd"] is not None: prices[m] = r["usd"]
    rp = conf.get("prices")
    if rp is not None and not isinstance(rp, dict): raise Refused("media.prices is not an object")
    for m, v in (rp or {}).items():
        prices[m] = v
        sources[m] = _SOURCE_ROUTING
    conf.update(prices=prices, price_sources=sources, price_units=units)
    return conf


class Budget:

    """One per job, kept for all of its calls, retries included; day spend comes from the persisted ledger."""
    def __init__(self, max_usd=None, conf=None, spent=0, day_spent=None):
        conf = config() if conf is None else (conf or {})
        if not isinstance(conf, dict): raise Refused("media config is not an object")
        self.cap = _num(conf.get("job_usd", 0), "media.job_usd")
        if max_usd is not None: self.cap = min(self.cap, _num(max_usd, "max_usd"))
        self.day_cap = _num(conf.get("day_usd", 0), "media.day_usd")
        prices = conf.get("prices") or {}
        if not isinstance(prices, dict): raise Refused("media.prices is not an object")
        self.prices = prices
        self.sources = conf.get("price_sources") or {}
        self.units = conf.get("price_units") or {}
        self.spent = _num(spent, "job spent")
        self.day_spent = _num(day_spent, "day spent") if day_spent is not None else Decimal(0)   # both caps default to $0: an absent day_usd still caps the day

    def quote(self, model, units):
        """Expected USD for model x units; unknown price or bad units refuses before booking."""
        if self.prices.get(model) is None: raise Refused(f"no media.prices entry for {model!r}")
        n = _num(units, "units")
        if not n: raise Refused("units is 0")
        return _num(self.prices[model], f"media.prices[{model!r}]") * n

    def call(self, model, units, provider):
        """provider(model, units), only if the price fits what is left of the job and day caps. The price is booked first: a call that raises may still have been billed."""
        cost = self.quote(model, units)
        if self.spent + cost > self.cap:
            raise Refused(f"cost_cap: ${cost} for {units} x {model} plus ${self.spent} already booked is over the job cap ${self.cap}")
        if self.day_spent is not None and self.day_spent + cost > self.day_cap:
            raise Refused(f"day_cap: ${cost} for {units} x {model} plus ${self.day_spent} already booked today is over the day cap ${self.day_cap}")
        self.spent += cost
        if self.day_spent is not None: self.day_spent += cost
        return provider(model, units)


def job_base(job):
    """The base job id a requeued/continuation brief shares, so a requeue does not reset its job spend."""
    import re
    return _paths.CHAIN.sub("", str(job or ""))


def ledger_day(now=None):
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))


def _fmt(v, what="usd"):
    d = _num(v, what)
    return format(d.normalize(), "f") if d else "0"


def read_ledger(path):
    """Parse media_spend.tsv rows. A missing ledger is empty; a malformed row refuses rather than undercounting spend."""
    lines = _lines(path, "media_spend.tsv")
    if lines is None: return []
    rows = []
    for i, line in enumerate(lines, 1):
        if not line.strip(): continue
        cols = line.split("\t")
        if i == 1 and cols == list(LEDGER_COLS): continue
        if len(cols) < 8 or cols[7] not in ("reserved", "settled"):
            raise Refused(f"media_spend.tsv row {i} is malformed: repair it before spending")
        usd = _num(cols[6], f"media_spend.tsv row {i} usd")
        _num(cols[5], f"media_spend.tsv row {i} units")
        rows.append({"ts": cols[0], "day": cols[1], "job": cols[2], "key": cols[3], "model": cols[4],
                     "units": cols[5], "usd": usd, "state": cols[7], "task": cols[8] if len(cols) > 8 else ""})
    return rows


def append_ledger(path, row):
    """Append one reserved/settled row, fsynced; creates the header on the first write."""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    vals = [row.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            row.get("day") or ledger_day(), job_base(row["job"]), row["key"], row["model"],
            _fmt(row["units"], "units"), _fmt(row["usd"]), row["state"], row.get("task") or "-"]
    line = "\t".join(str(v) for v in vals) + "\n"
    with open(p, "a") as f:
        if not p.stat().st_size:
            f.write(LEDGER_HEADER + "\n")
        f.write(line); f.flush(); os.fsync(f.fileno())


def ledger_totals(path, job=None, now=None):
    """(day_total, job_total) USD from media_spend.tsv. A settled row replaces reserved rows for the same job/key/day; unsettled reservations count."""
    rows = read_ledger(path)
    day = ledger_day(now)
    base = job_base(job) if job is not None else None

    def total(subset, per_day):
        key = lambda r: (r["job"], r["key"]) + ((r["day"],) if per_day else ())
        settled = {key(r): r["usd"] for r in subset if r["state"] == "settled"}
        return sum(settled.values(), Decimal(0)) + sum(r["usd"] for r in subset if r["state"] == "reserved" and key(r) not in settled)

    return total([r for r in rows if r["day"] == day], True), total([r for r in rows if base is not None and job_base(r["job"]) == base], False)


def redact(text, key=None):
    """Strip the key from any text that could reach an error message or record (never called with the key from a log)."""
    s = str(text)
    return s.replace(str(key), "[KEY]") if key else s


def key_path(conf=None):
    p = (conf or {}).get("key") if isinstance(conf, dict) else None
    return pathlib.Path(os.path.expanduser(str(p or os.environ.get("MEDIA_KEY_FILE") or "~/secrets/apimart_api_key")))


def read_key(conf=None):
    """The provider key read from its file at call time only. Its value is never returned in a record or printed."""
    p = key_path(conf)
    try: return secret_value(p.read_text())
    except OSError as e: raise Refused(f"no media key file: {p}") from e


def validate_download_url(url):
    """A public http(s) artifact URL. Resolve the host: a DNS name behind a loopback/private/ULA address is not public."""
    import ipaddress, socket
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url))
        if u.scheme not in ("http", "https") or not u.hostname or u.username is not None or u.password is not None:
            raise MediaError("refusing download URL with unsupported scheme, missing host or credentials")
        host = u.hostname.rstrip(".").lower()
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError as e:
        raise MediaError("refusing invalid download URL") from e
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith((".localhost", ".local", ".localdomain")):
        raise MediaError("refusing download URL on a local host")
    try: ips = [ipaddress.ip_address(host)]
    except ValueError:
        try: ips = [ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
        except (OSError, UnicodeError, ValueError) as e: raise MediaError("refusing download URL whose host does not resolve publicly") from e
    if not ips or any(not ip.is_global for ip in ips):
        raise MediaError("refusing download URL on a non-public address")
    return str(url)


class Client:

    """Small APIMart HTTP client with an injectable opener for tests; the key is read at request time, never stored on the instance."""
    def __init__(self, base=None, key=None, opener=None, timeout=120, conf=None):
        self.base = (base or BASE).rstrip("/")
        self._key, self._opener, self.timeout, self._conf = key, opener, timeout, conf

    def _key_value(self):
        return self._key if self._key is not None else read_key(self._conf)

    def _request(self, method, path, body=None):
        import urllib.error, urllib.request
        key = self._key_value()
        url = path if str(path).startswith(("http://", "https://")) else self.base + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        opener = self._opener or urllib.request.urlopen
        try:
            with opener(req, timeout=self.timeout) as r: raw = r.read()
        except urllib.error.HTTPError as e:
            try: msg = e.read().decode(errors="replace")[:300]
            except Exception: msg = ""
            msg = redact(msg, key)
            if method == "POST":
                if 400 <= e.code < 500: raise Refused(f"media submit refused: HTTP {e.code} {msg}")
                raise RuntimeError(f"media submit may have been accepted: HTTP {e.code} {msg}")
            if e.code == 429 or e.code >= 500: raise Transient(f"media task read retryable: HTTP {e.code} {msg}")
            raise RuntimeError(f"media task read failed: HTTP {e.code} {msg}")
        except Exception as e:
            msg = redact(f"{type(e).__name__}: {e}", key)[:300]
            if method == "POST": raise RuntimeError(f"media submit may have been accepted: {msg}")
            raise Transient(f"media task read retryable: {msg}")
        try: return json.loads(raw.decode())
        except (ValueError, UnicodeDecodeError) as e:
            raise MediaError(f"media {method} reply is not JSON: {type(e).__name__}") from e

    def post(self, path, body):
        return self._request("POST", path, body)

    def get(self, path):
        return self._request("GET", path)

    def download(self, url):
        import urllib.request
        key = self._key_value()
        validate_download_url(url)

        class SafeRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                validate_download_url(newurl)
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        opener = self._opener or urllib.request.build_opener(SafeRedirect()).open
        try:
            with opener(urllib.request.Request(str(url), method="GET"), timeout=self.timeout) as r: data = r.read()
        except Exception as e:
            raise RuntimeError("media download failed: " + redact(f"{type(e).__name__}: {e}", key)[:300]) from e
        if not data: raise MediaError("media download was empty")
        return data


def _json_num(d):
    d = Decimal(d)
    return int(d) if d == d.to_integral_value() else float(d)


def _positive(v, what, allow_zero=False):
    d = _num(v, what)
    if not d and not allow_zero: raise Refused(f"{what} must be a positive number: {v!r}")
    return d


def _safe_cell(v, what):
    s = str(v)
    if not s or any(c in s for c in "\t\r\n"): raise Refused(f"{what} is empty or contains a control character")
    return s


def _spec_obj(text, what="media spec"):
    try: d = json.loads(text)
    except ValueError as e: raise Refused(f"{what} is not valid JSON: {e}") from e
    if not isinstance(d, dict): raise Refused("media spec JSON must be an object")
    return d


def parse_spec(spec):
    """Accept a dict, a JSON string, or `music|video [JSON or prompt]`; returns a normalized dict with kind music|video."""
    if isinstance(spec, dict): d = dict(spec)
    elif isinstance(spec, str):
        s = spec.strip()
        if not s: raise Refused("media spec is empty")
        if s.startswith("{"): d = _spec_obj(s)
        else:
            head, _, rest = s.partition(" ")
            head, rest = head.strip().lower(), rest.strip()
            if rest.startswith("{"): d = {"kind": head, **_spec_obj(rest)}
            else: d = {"kind": head, **({"prompt": rest} if rest else {})}
    else: raise Refused("media spec must be an object or string")
    if not isinstance(d, dict): raise Refused("media spec must be an object")
    kind = str(d.get("kind") or d.get("type") or "").strip().lower()
    kind = "video" if kind in ("clip", "clips", "video", "videos") else "music" if kind in ("song", "songs", "music") else kind
    if kind not in ("music", "video"): raise Refused("media kind must be music or video")
    d["kind"] = kind
    return d


def music_body(prompt, model="flowmusic", title="track", seconds=10, version="lyria-3.5", bpm=None):
    body = {"model": model, "version": version, "title": title, "sound_prompt": prompt, "length": _json_num(_positive(seconds, "seconds"))}
    if bpm not in (None, ""): body["bpm"] = str(_positive(bpm, "bpm"))
    return body


def video_body(prompt, model="seedance-2.5", seconds=5, resolution=None, image_url=None):
    base, _, res_alias = str(model).partition("@")
    body = {"model": base, "prompt": prompt, "duration": _json_num(_positive(seconds, "seconds")), "resolution": resolution or res_alias or "720p"}
    if image_url:
        if base.startswith("seedance-2.5"): body["image_with_roles"] = [{"url": image_url, "role": "first_frame"}]
        else: body["image_urls"] = [image_url]
    return body


def billable_units(kind, body, model, conf):
    """Units the configured price is for. A brief cannot name units: that would reprice the same provider call under its cap."""
    unit = str((conf.get("price_units") or {}).get(model) or "").strip().lower()
    if unit in ("track", "clip", "generation", "request", "image"): return Decimal(1)
    if unit == "second" or kind != "music":
        return _positive(body.get("duration", body.get("length")), "billable seconds")
    return Decimal(1)


def _task_id(reply):
    if isinstance(reply, dict):
        d = reply.get("data")
        if isinstance(d, list) and d and isinstance(d[0], dict) and d[0].get("task_id"): return _safe_cell(d[0]["task_id"], "provider task id")
        if isinstance(d, dict) and d.get("task_id"): return _safe_cell(d["task_id"], "provider task id")
        if reply.get("task_id"): return _safe_cell(reply["task_id"], "provider task id")
    raise MediaError("provider submit reply has no task id")


def music(client, prompt=None, *, body=None, model="flowmusic", title="track", seconds=10, version="lyria-3.5", bpm=None):
    """POST /v1/music/generations -> task id. Accepts a prebuilt body (so the cache key and request cannot drift)."""
    b = body if body is not None else music_body(prompt, model=model, title=title, seconds=seconds, version=version, bpm=bpm)
    if not isinstance(b, dict): raise Refused("music body must be an object")
    return _task_id(client.post("/v1/music/generations", b))


def video(client, prompt=None, *, body=None, model="seedance-2.5", seconds=5, resolution=None, image_url=None):
    """POST /v1/videos/generations -> task id. Accepts a prebuilt body."""
    b = body if body is not None else video_body(prompt, model=model, seconds=seconds, resolution=resolution, image_url=image_url)
    if not isinstance(b, dict): raise Refused("video body must be an object")
    return _task_id(client.post("/v1/videos/generations", b))


def task_path(kind, tid):
    return f"/v1/music/tasks/{tid}" if kind == "music" else f"/v1/tasks/{tid}"


def _result_url(res, kind):
    if not isinstance(res, dict): raise MediaError("media task result is not an object")
    items = (res.get("music") or res.get("audio") or []) if kind == "music" else (res.get("videos") or [])
    keys = ("wav_url", "audio_url", "url") if kind == "music" else ("url", "video_url")
    if items:
        m = items[0]
        u = next((m.get(k) for k in keys if m.get(k)), None) if isinstance(m, dict) else m
        if u: return u[0] if isinstance(u, list) else u
    if isinstance(res.get("url"), str): return res["url"]
    raise MediaError("media task result has no artifact URL")


def _parse_charge(v):
    if v is None or isinstance(v, bool): return None
    try: d = Decimal(str(v))
    except (InvalidOperation, ValueError): return None
    return d if d.is_finite() and d >= 0 else None


def _wait(client, kind, tid, timeout, interval, sleep):
    path, deadline = task_path(kind, tid), time.time() + timeout
    while time.time() < deadline:
        try: reply = client.get(path)
        except Transient: reply = None
        if reply is not None:
            d = reply.get("data") if isinstance(reply, dict) else None
            if not isinstance(d, dict): raise MediaError(f"media task {tid} reply has no data object")
            st = d.get("status")
            if st in ("completed", "succeeded"):
                cost = _parse_charge(d.get("cost"))
                if cost is None and isinstance(d.get("result"), dict): cost = _parse_charge(d["result"].get("cost"))
                return _result_url(d.get("result"), kind), cost
            if st in ("failed", "error", "cancelled"):
                raise MediaError(f"media task {tid} {st}: {str(d.get('error') or st)[:200]}")
        if interval: sleep(interval)
    raise TimeoutError(f"media task {tid} still pending after {timeout}s")


@contextmanager
def _locked(path):
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try: yield
        finally: fcntl.flock(fh, fcntl.LOCK_UN)


def _atomic_write(path, data, mode=0o644):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmpname = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = pathlib.Path(tmpname)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data); fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, mode); os.replace(tmp, path)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except OSError: pass
    finally:
        try: tmp.unlink()
        except FileNotFoundError: pass


def _file_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""): h.update(b)
    return h.hexdigest()


def _resolve(cwd, raw):
    p = pathlib.Path(os.path.expanduser(str(raw)))
    return p if p.is_absolute() else pathlib.Path(cwd) / p


def _hash_input(raw, cwd, what="media input"):
    p = _resolve(cwd, raw)
    try: return _file_sha(p)
    except OSError as e: raise Refused(f"{what} unreadable: {p}: {e}") from e


def _build_request(s, job, cwd):
    kind, prompt = s["kind"], s.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip(): raise Refused("media spec needs a non-empty prompt")
    prompt = prompt.strip()
    model = _safe_cell(str(s.get("model") or DEFAULT_MODEL[kind]).strip(), f"{kind} model")
    seconds = _positive(s.get("seconds", s.get("duration", DEFAULT_SECONDS[kind])), "seconds")
    raw_inputs = s.get("inputs") or []   # one path string is one input, not one per character
    inputs = [_hash_input(raw, cwd) for raw in ([raw_inputs] if isinstance(raw_inputs, (str, os.PathLike)) else list(raw_inputs))]
    if kind == "music":
        body = music_body(prompt, model=model, title=str(s.get("title") or s.get("name") or "track").strip(), seconds=seconds,
                          version=str(s.get("version") or "lyria-3.5"), bpm=s.get("bpm"))
        return "music", model, body, inputs
    image_url = s.get("image_url")
    if s.get("image"):
        p = _resolve(cwd, s["image"])
        try: data = p.read_bytes()
        except OSError as e: raise Refused(f"media input image unreadable: {p}: {e}") from e
        inputs.insert(0, hashlib.sha256(data).hexdigest())
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(p.suffix.lower(), "image/png")
        image_url = "data:" + mime + ";base64," + base64.b64encode(data).decode()
    elif image_url:
        inputs.insert(0, hashlib.sha256(str(image_url).encode()).hexdigest())
    body = video_body(prompt, model=model, seconds=seconds, resolution=s.get("resolution") or s.get("res"), image_url=image_url)
    return "video", model, body, inputs


def request_key(body, inputs):
    """sha256(model + canonical request body + sha256 of each input)."""
    return hashlib.sha256(json.dumps({"model": body.get("model"), "body": body, "inputs": list(inputs)}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _resolved_conf(conf):
    if conf is None: return config()
    if not isinstance(conf, dict): raise Refused("media config is not an object")
    c = dict(conf)
    if isinstance(c.get("prices"), dict):
        src = dict(c.get("price_sources") or {})
        for m in c["prices"]: src.setdefault(m, _SOURCE_ROUTING)
        c["price_sources"] = src
        if not isinstance(c.get("price_units"), dict):
            try: c["price_units"] = {m: r["unit"] for m, r in price_table().items()}
            except Refused: c["price_units"] = {}
    return c


def _price(conf, model):
    return _positive((conf.get("prices") or {}).get(model), f"media.prices[{model!r}]", allow_zero=True)


def _ts(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def _state_paths(out_dir, job):
    base = job_base(job)
    out = [out_dir / f"{job}.media.json"]
    if base and base != job: out.append(out_dir / f"{base}.media.json")
    return out


def _read_state(path):
    try: d = json.loads(path.read_text())
    except FileNotFoundError: return None
    except (OSError, ValueError) as e: raise Refused(f"{path.name} unreadable: {e}") from e
    if not isinstance(d, dict): raise Refused(f"{path.name} malformed: not an object")
    return d


def _write_state(path, state):
    _atomic_write(path, json.dumps(state, sort_keys=True, indent=1).encode() + b"\n")


def _reserved_usd(ledger, job, key):
    base = job_base(job)
    vals = [r["usd"] for r in read_ledger(ledger) if r["state"] == "reserved" and r["job"] == base and r["key"] == key]
    return sum(vals, Decimal(0)) if vals else None


def _write_receipt(path, receipt):
    _atomic_write(path, json.dumps(receipt, sort_keys=True, indent=1).encode() + b"\n")


def _cached(out_dir, key):
    cdir = out_dir / "media-cache" / key
    try:
        stored = json.loads((cdir / "receipt.json").read_text()); data = (cdir / "artifact").read_bytes()
    except (OSError, ValueError): return None
    if not isinstance(stored, dict) or not data or hashlib.sha256(data).hexdigest() != stored.get("artifact_sha256"): return None
    return data, stored


def fetch(job, spec, *, client=None, dest=None, cwd=None, root=None, out_dir=None,
          conf=None, key=None, default_prompt=None, poll_timeout=900, poll_interval=5, sleep=time.sleep, now=None):
    """Fetch one music/video artifact on the host. Returns the receipt dict (artifact path in receipt['artifact']).
    Refuses on any unset/$0 job or day cap or missing price before a POST; a cache hit or a matching submitted task makes no POST."""
    job = _safe_cell(job, "job id")
    s = parse_spec(spec)
    if default_prompt is not None and not s.get("prompt"): s["prompt"] = default_prompt
    root = pathlib.Path(root).resolve() if root is not None else ROOT
    out_dir = pathlib.Path(out_dir).resolve() if out_dir is not None else root / "out"
    cwd_path = pathlib.Path(cwd).resolve() if cwd is not None else root
    kind, model, body, inputs = _build_request(s, job, cwd_path)
    ckey = request_key(body, inputs)
    ledger = root / "media_spend.tsv"
    now = time.time() if now is None else now
    iso, day = _ts(now), ledger_day(now)
    raw_dest = dest if dest is not None else (s.get("out") or s.get("dest") or s.get("output"))
    dest_path = _resolve(cwd_path, raw_dest) if raw_dest is not None else out_dir / f"{job}{EXT[kind]}"
    receipt_path = out_dir / f"{job}.media.receipt.json"
    state_paths = _state_paths(out_dir, job)
    confx = _resolved_conf(conf)

    cached = _cached(out_dir, ckey)
    if cached is not None:
        data, stored = cached
        _atomic_write(dest_path, data)
        receipt = dict(stored)
        receipt.update({"job": job, "artifact": str(dest_path), "cache_key": ckey, "cached": True, "cached_at": iso,
                        "settled_charge_usd": 0.0, "booked_usd": 0.0, "charge_source": "cache",
                        "origin_job": stored.get("job"), "origin_settled_charge_usd": stored.get("settled_charge_usd"),
                        "origin_booked_usd": stored.get("booked_usd"), "ts": iso})
        _write_receipt(receipt_path, receipt)
        return receipt

    def resumed_state():
        for sp in state_paths:
            st = _read_state(sp)
            if st is None: continue
            if st.get("key") != ckey:
                if st.get("state") not in (None, "settled", "cached"): raise Refused(f"{job}: media state exists for a different request; use a new job id")
                continue
            if not (st.get("vendor_task_id") or st.get("task_id")): raise Refused(f"{sp.name} has no vendor task id: repair it before resuming")
            return st
        return None

    st0 = resumed_state()
    if "units" in s: raise Refused("media units are derived from the priced unit, not the brief")
    units_val = billable_units(kind, body, body["model"], confx)
    client_obj = client if client is not None else Client(key=key, conf=confx)
    resuming = False

    def rec(tid, st, **extra):
        return {"job": job, "key": ckey, "kind": kind, "model": body["model"], "units": _json_num(units_val),
                "vendor_task_id": tid, "request_sha256": ckey, "state": st, "ts": iso,
                "artifact": str(dest_path), **extra}

    def resume_meta(st):
        tid0 = _safe_cell(st.get("vendor_task_id") or st.get("task_id"), "vendor task id")
        rc = _reserved_usd(ledger, job, ckey)
        if rc is None: rc = _price(confx, body["model"]) * units_val
        _write_state(state_paths[0], rec(tid0, "submitted"))
        return tid0, rc

    if st0 is not None:
        resuming = True; tid, reserved_cost = resume_meta(st0)
    else:
        with _locked(ledger):
            st0 = resumed_state()
            if st0 is not None:
                resuming = True; tid, reserved_cost = resume_meta(st0)
            else:
                day_total, job_total = ledger_totals(ledger, job=job, now=now)
                budget = Budget(max_usd=s.get("max_usd"), conf=confx, spent=job_total, day_spent=day_total)
                price_model = body["model"]
                def provider(price_m, u):
                    cost = budget.quote(price_m, u)
                    append_ledger(ledger, {"ts": iso, "day": day, "job": job, "key": ckey, "model": price_m,
                                           "units": _fmt(u, "units"), "usd": cost, "state": "reserved", "task": "-"})
                    new_tid = _safe_cell(music(client_obj, body=body) if kind == "music" else video(client_obj, body=body), "provider task id")
                    _write_state(state_paths[0], rec(new_tid, "submitted"))
                    return new_tid
                tid = budget.call(price_model, units_val, provider)
                reserved_cost = budget.quote(price_model, units_val)

    url, resp_cost = _wait(client_obj, kind, tid, poll_timeout, poll_interval, sleep)
    data = client_obj.download(url)
    if not isinstance(data, (bytes, bytearray)) or not data: raise MediaError("media download was empty")
    data = bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    _atomic_write(dest_path, data)
    booked = resp_cost if resp_cost is not None else reserved_cost
    unit_price = _price(confx, body["model"])
    receipt = {
        "job": job, "kind": kind, "model": body["model"],
        "units": _json_num(units_val), "unit_price_usd": _json_num(unit_price),
        "price_source": (confx.get("price_sources") or {}).get(body["model"], "unknown"),
        "vendor_task_id": tid, "cache_key": ckey, "request_sha256": ckey,
        "artifact": str(dest_path), "artifact_sha256": sha,
        "settled_charge_usd": None if resp_cost is None else _json_num(resp_cost),
        "booked_usd": _json_num(booked), "reserved_usd": _json_num(reserved_cost),
        "charge_source": "response" if resp_cost is not None else "reserved",
        "cached": False, "resumed": resuming, "ts": iso,
    }
    with _locked(ledger):
        append_ledger(ledger, {"ts": iso, "day": day, "job": job, "key": ckey, "model": body["model"],
                               "units": _fmt(units_val, "units"), "usd": booked, "state": "settled", "task": tid})
    _write_receipt(receipt_path, receipt)
    try:
        cdir = out_dir / "media-cache" / ckey
        _atomic_write(cdir / "artifact", data); _write_receipt(cdir / "receipt.json", receipt)
    except OSError: pass
    _write_state(state_paths[0], rec(tid, "settled", artifact_sha256=sha, cache_key=ckey))
    return receipt


SEARCH_KEY = pathlib.Path.home() / "secrets/omp_api.key"
SEARCH_URL = "https://cloud.stencil.so/v1/search"
SEARCH_RETRY_S = 2


def _search_key():
    try: key = SEARCH_KEY.read_text().strip()
    except OSError: key = ""
    if not key: sys.exit(f"search failed: no key (missing, unreadable or empty: {SEARCH_KEY})")
    return key

def _search_fetch(req):
    """Reply JSON; one retry on 429, 5xx, a network error or a cut-off reply. Any other HTTP error ends at once."""
    for last in (False, True):
        try:
            with urllib.request.urlopen(req, timeout=60) as r: return json.load(r)
        except urllib.error.HTTPError as e:   # the code only
            why, again = f"HTTP {e.code}", e.code == 429 or e.code >= 500
        except (OSError, http.client.HTTPException, ValueError) as e:   # URLError and timeouts are OSErrors; the type only
            why, again = type(e).__name__, True
        if last or not again: sys.exit(f"search failed: {why}")
        time.sleep(SEARCH_RETRY_S)

def search(words):
    """`swarm search QUERY...`: web search billed to the OMP pass (Stencil Cloud /v1/search, Parallel's response shape). Any host swarm job may call it."""
    q = " ".join(words).strip()
    if not q: sys.exit("usage: swarm search QUERY...")
    req = urllib.request.Request(SEARCH_URL, data=json.dumps({"objective": q, "search_queries": [q], "mode": "fast"}).encode(),
                                 headers={"Authorization": "Bearer " + _search_key(), "Content-Type": "application/json", "User-Agent": "swarm-websearch"})
    body = _search_fetch(req)
    for r in body.get("results", [])[:8]:
        print(r.get("title") or "", r.get("url") or "", " ".join(r.get("excerpts") or [])[:600], sep="\n", end="\n\n")
