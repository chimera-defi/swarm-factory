"""Schema-validated config loader and read-only SQLite reports."""
import datetime as dt
import json
import pathlib
import re
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from swarm.core import config
from swarm.addons import reports


def valid_cfg():
    lane = {"tool": "opencode", "model": "test/m", "gateway": "test", "privacy": "any", "cap": 1, "time_limit_s": 3600, "cost": "test"}
    return {
        "schedule": {"total": 8},
        "lanes": {
            "alpha": {**lane, "cap": 2, "max_cap": 4},
            "beta": {**lane, "max_cap": 8},
        },
        "kinds": {"build": ["alpha", "beta"]},
        "quota": {"go_stop_percent": {}},
        "repos": {"workspace": "/tmp/work", "public": ["/tmp/pub"], "safe": [], "private": [], "shared_dirs": []},
        "landing": {"hold": [
            {"repo": "workspace", "owner": "ops", "until": "2030-01-01T00:00:00Z", "why": "maintenance"},
        ]},
        "key_refs": {"model": "env:MODEL_KEY", "other": "file:team-key"},
    }


def iso(ts):
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_validate_accepts_valid_config():
    cfg = valid_cfg()
    assert config.validate(cfg) == []
    assert config.lane(cfg, "alpha") == cfg["lanes"]["alpha"]
    assert config.lane(cfg, "missing") is None
    assert config.repo(cfg, "workspace") == "/tmp/work"
    assert config.repo(cfg, "missing") is None


def _config_key_strings():
    import ast
    out = set()
    for path in [*(ROOT / "src").rglob("*.py"), *(p for p in ROOT.glob("*.py") if not p.name.startswith("test_")), ROOT / "swarm"]:
        if path.name == "config.py":
            tree = ast.parse(path.read_text())
            skip = {id(c) for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("SITE_NEUTRAL", "TUNING_DEFAULTS") for t in n.targets) for c in ast.walk(n)}
            out |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip}
        else:
            out |= set(re.findall(r'["\']([A-Za-z0-9_]+)["\']', path.read_text()))
    return out


def test_every_example_and_default_key_is_read_by_a_module():
    keys = set()
    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items(): keys.add(k); walk(v)
    walk(json.loads((ROOT / "examples" / "routing.example.json").read_text()))
    keys |= set(config.SITE_NEUTRAL) | set(config.TUNING_DEFAULTS)
    missing = sorted(k for k in keys if k not in _config_key_strings())
    assert not missing, f"config keys read by no module: {missing}"


def test_validate_rejects_schedule_total_over_30():
    cfg = valid_cfg()
    cfg["schedule"]["total"] = 31
    errors = config.validate(cfg)
    assert any("schedule.total" in e and "30" in e for e in errors)


def test_validate_rejects_lane_max_cap_over_8():
    cfg = valid_cfg()
    cfg["lanes"]["alpha"]["max_cap"] = 9
    cfg["lanes"]["alpha"]["cap"] = 3
    errors = config.validate(cfg)
    assert any("max_cap" in e and "8" in e for e in errors)
    cfg = valid_cfg()
    cfg["lanes"]["alpha"]["cap"] = 5
    cfg["landing"]["hold"] = [{"repo": "workspace", "owner": "ops", "until": "2030-01-01T00:00:00Z"}]
    errors = config.validate(cfg)
    assert any("cap must be <= max_cap" in e for e in errors) and any("why" in e for e in errors)


def test_validate_rejects_malformed_holds():
    cfg = valid_cfg()
    cfg["landing"]["hold"] = [
        {"repo": "workspace", "owner": "ops", "until": "2030-01-01T00:00:00Z"},  # no why
        "flat-string-hold",                                                     # legacy shape
        {"repo": "", "owner": "ops", "until": "2030-01-01T00:00:00Z", "why": "x"},
    ]
    errors = config.validate(cfg)
    assert len(errors) >= 3
    assert any("why" in e for e in errors)
    assert any("object" in e for e in errors)
    assert any("empty" in e for e in errors)


def test_validate_accepts_branch_hold_and_rejects_bad_branch():
    cfg = valid_cfg()
    cfg["landing"]["hold"] = [{"repo": "workspace", "owner": "ops", "until": "2030-01-01T00:00:00Z", "why": "no land",
                               "branch": "lane/cf2-driftband-1226-swarm"}]
    assert config.validate(cfg) == []
    for bad in ("", "   ", 42):
        cfg["landing"]["hold"][0]["branch"] = bad
        errors = config.validate(cfg)
        assert any(".branch" in e for e in errors), errors


def test_validate_rejects_bad_key_ref_prefix():
    cfg = valid_cfg()
    cfg["key_refs"]["model"] = "vault:secret"
    cfg["lanes"]["alpha"]["key_ref"] = "plain-text"
    errors = config.validate(cfg)
    assert len(errors) == 2
    assert all("env: or file:" in e for e in errors)


def test_save_and_load_round_trip(tmp_path):
    cfg = valid_cfg()
    path = tmp_path / "nested" / "routing.json"
    config.save(path, cfg)
    assert config.load(path) == cfg
    assert json.loads(path.read_text()) == cfg
    assert not list(path.parent.glob("*.tmp"))
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".routing.json.")]


def test_routing_config_has_one_source_path(monkeypatch):
    """One per-user file is the single source of task routing: $SWARM_ROUTING, else $CRSS_HOME/routing.json, else ~/.config/crss/routing.json."""
    monkeypatch.setenv("SWARM_ROUTING", "/tmp/one/routing.json")
    assert config._env_path() == pathlib.Path("/tmp/one/routing.json")
    monkeypatch.delenv("SWARM_ROUTING")
    monkeypatch.setenv("CRSS_HOME", "/tmp/crsshome")
    assert config._env_path() == pathlib.Path("/tmp/crsshome/routing.json")
    monkeypatch.delenv("CRSS_HOME")
    monkeypatch.setenv("HOME", "/tmp/user")
    assert config._env_path() == pathlib.Path("/tmp/user/.config/crss/routing.json")


def test_save_rejects_invalid_config_and_keeps_old_file(tmp_path):
    path = tmp_path / "routing.json"
    cfg = valid_cfg()
    config.save(path, cfg)
    before = path.read_text()
    bad = valid_cfg()
    bad["schedule"]["total"] = 99
    try:
        config.save(path, bad)
        assert False, "save should validate"
    except ValueError as exc:
        assert "schedule.total" in str(exc)
    assert path.read_text() == before
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(bad))
    for strict in (True, False):
        try:
            config.load(bad_path, strict=strict)
            assert False, "bad routing file should not load"
        except (SystemExit, ValueError):
            pass


def test_shared_flat_report_helpers():
    now = dt.datetime(2027, 1, 10, tzinfo=dt.timezone.utc)
    assert reports.parse_day("Jan 16, 2027", now) == dt.datetime(2027, 1, 16, tzinfo=dt.timezone.utc)
    assert reports.parse_day("Feb 30", now) is None
    assert reports.fmt_tokens(123456) == "123.5k" and reports.fmt_tokens(123456, thousand_nd=0) == "123k"
    assert reports.percentile([10, 20], .9) == 20 and reports.percentile([10, 20], .9, high=False) == 10
    row = {"tokens_in": 100, "tokens_out": 7, "tok_cache_combined": 30, "where_run": "box"}
    assert reports.job_token_parts(row) == (70.0, 7, 30, True)
    assert reports.job_token_parts({"tokens_in": "100", "tok_cache_combined": "30", "where_run": "box"})[0] == 70.0
    assert reports.fmt_tokens(999.8, thousand_nd=0, small_nd=0) == "1000"
    assert reports.plan_cost(40, 30, used=.25) == (10.0, 0.25, "quota")


def make_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE task(
            id TEXT PRIMARY KEY, ask TEXT, project TEXT, kind TEXT,
            state TEXT NOT NULL, step TEXT NOT NULL, why TEXT, owner TEXT, until TEXT,
            branch TEXT, source_sha TEXT, landed_sha TEXT, replaced_by TEXT,
            created TEXT NOT NULL, changed TEXT NOT NULL);
        CREATE TABLE attempt(
            id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL, number INTEGER NOT NULL,
            lane TEXT, model TEXT, where_ran TEXT, start TEXT, end TEXT,
            result TEXT, cause TEXT, receipt_path TEXT, tokens INTEGER DEFAULT 0);
        """
    )
    now = dt.datetime.now(dt.timezone.utc)
    recent = iso(now - dt.timedelta(hours=1))
    old = iso(now - dt.timedelta(hours=48))
    tasks = [
        ("o1", "workspace", "build", "open", recent),
        ("o2", "workspace", "review", "open", recent),
        ("o3", "other", "build", "open", recent),
        ("l1", "workspace", "build", "landed", recent),
        ("l2", "other", "review", "landed", recent),
        ("a1", "workspace", "build", "archived", old),
    ]
    for tid, project, kind, state, ts in tasks:
        conn.execute(
            "INSERT INTO task(id, project, kind, state, step, created, changed) VALUES(?,?,?,?,?,?,?)",
            (tid, project, kind, state, state, ts, ts),
        )
    attempts = [
        ("o1", 1, "lane-a", recent, iso(now - dt.timedelta(minutes=40)), "ok", 100),
        ("o1", 2, "lane-a", recent, iso(now - dt.timedelta(minutes=20)), "failed", 50),
        ("o2", 1, "lane-b", recent, iso(now - dt.timedelta(minutes=10)), "ok", 25),
        ("l1", 1, "lane-a", recent, iso(now - dt.timedelta(minutes=30)), "ok", 200),
        ("l1", 2, "lane-b", recent, iso(now - dt.timedelta(minutes=5)), "ok", 100),
        ("l2", 1, "lane-a", recent, iso(now - dt.timedelta(minutes=45)), "success", 40),
        ("a1", 1, "lane-a", old, iso(now - dt.timedelta(hours=47)), "ok", 999),
    ]
    for task, number, lane, start, end, result, tokens in attempts:
        conn.execute(
            "INSERT INTO attempt(task, number, lane, start, end, result, tokens) VALUES(?,?,?,?,?,?,?)",
            (task, number, lane, start, end, result, tokens),
        )
    conn.commit()
    conn.close()


def test_reports_connection_is_read_only(tmp_path):
    db = tmp_path / "telemetry.db"
    make_db(db)
    conn = reports._connect(db)
    try:
        try:
            conn.execute("CREATE TABLE nope(x)")
            assert False, "read-only connection must reject writes"
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("UPDATE task SET state='x'")
            assert False, "read-only connection must reject updates"
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()


def test_site_block_owns_the_hard_coded_host_paths(tmp_path, monkeypatch):
    from swarm.core.landing import ready
    r = tmp_path / "routing.json"
    r.write_text(json.dumps({"site": {"local_state": str(tmp_path / "state")}}))
    monkeypatch.setattr(config, "PATH", r)
    (tmp_path / "state").mkdir()
    assert ready.throwaway_repo(tmp_path / "state" / "repo")
    assert not ready.throwaway_repo(tmp_path / "elsewhere")
