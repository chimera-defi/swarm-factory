"""Focused unit tests for the media add-on: caps, ledger, specs, prices, and hook/shim compatibility."""
import pathlib
import sys

import pytest
from conftest import lane, write_routing

REPO = pathlib.Path(__file__).resolve().parent.parent
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.addons import media


def test_budget_decimal_math_and_refusals():
    conf = {"job_usd": 0.3, "day_usd": 0.25, "prices": {"img": 0.1}}
    b = media.Budget(conf=conf)
    calls = []
    assert b.quote("img", 2) == media.Decimal("0.2")
    with pytest.raises(media.Refused, match="day_cap"):
        b.call("img", 3, lambda model, units: calls.append((model, units)))
    assert calls == [] and b.spent == 0
    assert b.call("img", 2, lambda model, units: calls.append((model, units))) is None
    with pytest.raises(media.Refused, match="day_cap"):
        b.call("img", 1, lambda model, units: calls.append((model, units)))
    assert calls == [("img", 2)]


def test_ledger_reserved_settled_and_base_job(tmp_path):
    path = tmp_path / "media_spend.tsv"
    day = media.ledger_day()
    media.append_ledger(path, {"day": day, "job": "j-cont", "key": "k", "model": "m",
                               "units": 1, "usd": "0.2", "state": "reserved"})
    assert media.ledger_totals(path, job="j") == (media.Decimal("0.2"), media.Decimal("0.2"))
    media.append_ledger(path, {"day": day, "job": "j-cont", "key": "k", "model": "m",
                               "units": 1, "usd": "0.15", "state": "settled"})
    assert media.ledger_totals(path, job="j-cont") == (media.Decimal("0.15"), media.Decimal("0.15"))


def test_ledger_skips_a_header_after_blank_lines(tmp_path):
    path = tmp_path / "media_spend.tsv"
    path.write_text("\n" + media.LEDGER_HEADER + "\n2026-12-24T00:00:00Z\t2026-12-24\tj\tk\tm\t1\t0.2\treserved\t-\n")
    assert media.ledger_totals(path, job="j")[1] == media.Decimal("0.2")


def test_config_is_the_media_section(tmp_path):
    route = write_routing(tmp_path / "route.json", {"a": lane()}, media={"job_usd": 0.3, "day_usd": 1, "prices": {"img": 0.1}})
    conf = media.config(route)
    assert conf["job_usd"] == 0.3 and conf["prices"]["img"] == 0.1


def test_media_and_search_are_off_until_configured(tmp_path):
    spec = {"kind": "music", "prompt": "p"}
    with pytest.raises(media.Refused, match="media.default_models"):
        media.fetch("j", spec, root=tmp_path, conf={})
    with pytest.raises(media.Refused, match="media.base_url"):
        media.fetch("j", spec, root=tmp_path, conf={"default_models": {"music": "song@v2"}})
    with pytest.raises(media.Refused, match="no media.prices entry"):
        media.fetch("j", spec, client=_Provider(), root=tmp_path, conf={"default_models": {"music": "song@v2"}, "job_usd": 1, "day_usd": 1})
    with pytest.raises(SystemExit, match="search.url"):
        media.search(["words"])


def test_the_default_model_carries_its_version(tmp_path):
    conf = {"default_models": {"music": "song@v2"}}
    for spec, version in (({}, "v2"), ({"model": "song"}, "v2"), ({"model": "other"}, None), ({"version": "v3"}, "v3")):
        body = media._build_request({"kind": "music", "prompt": "p", **spec}, "j", tmp_path, conf)[2]
        assert body.get("version") == version and "@" not in body["model"]


def test_job_helpers():
    assert media.parse_spec("music calm song") == {"kind": "music", "prompt": "calm song"}
    assert media.music_body("p", seconds=5)["length"] == 5
    assert media.job_base("job-cont-retry") == "job"


def test_build_request_accepts_str_path_and_list_inputs(tmp_path):
    """_build_request hashes a single str, a single Path, and a list of inputs uniformly."""
    import hashlib
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_bytes(b"alpha")
    b.write_bytes(b"beta")
    sha_a = hashlib.sha256(b"alpha").hexdigest()
    sha_b = hashlib.sha256(b"beta").hexdigest()
    _, _, _, from_str = media._build_request({"kind": "music", "prompt": "calm", "model": "m", "inputs": str(a)}, "j", tmp_path)
    _, _, _, from_path = media._build_request({"kind": "music", "prompt": "calm", "model": "m", "inputs": a}, "j", tmp_path)
    _, _, _, from_list = media._build_request({"kind": "music", "prompt": "calm", "model": "m", "inputs": [str(a), b]}, "j", tmp_path)
    assert from_str == [sha_a]
    assert from_path == [sha_a]
    assert from_list == [sha_a, sha_b]


class _Provider:
    def __init__(self, fail_poll=False):
        self.fail_poll, self.posts = fail_poll, 0

    def post(self, path, body):
        self.posts += 1
        return {"data": [{"task_id": "task_1"}]}

    def get(self, path):
        if self.fail_poll:
            raise RuntimeError("boom during poll")
        return {"data": {"status": "completed", "cost": 0.06, "result": {"music": [{"wav_url": "https://cdn.example.test/a.wav"}]}}}

    def download(self, url):
        return b"WAV"


def test_a_rerun_after_a_failed_poll_never_buys_the_media_again(tmp_path):
    conf = {"job_usd": 1, "day_usd": 1, "prices": {"flowmusic": 0.3}}
    spec = {"kind": "music", "prompt": "a calm instrumental", "model": "flowmusic"}
    with pytest.raises(RuntimeError, match="boom"):
        media.fetch("j1", spec, client=_Provider(fail_poll=True), root=tmp_path, conf=conf)
    again = _Provider()
    assert media.fetch("j1", spec, client=again, root=tmp_path, conf=conf)["resumed"] is True
    assert again.posts == 0 and media.ledger_totals(tmp_path / "media_spend.tsv", job="j1")[0] == media.Decimal("0.06")


def test_a_brief_names_only_files_inside_the_job_folder(tmp_path):
    """The media header is written by agents: it may neither send a host file to the provider nor write one."""
    job, conf = tmp_path / "job", {"job_usd": 1, "day_usd": 1, "prices": {"m": 0.1}, "price_units": {"m": "clip"}}
    job.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"private")
    (job / "link.png").symlink_to(outside)
    (job / "up").symlink_to(tmp_path)
    (job / "own.png").write_bytes(b"own")
    for bad in ({"image": str(outside)}, {"image": "../outside.png"}, {"image": "link.png"}, {"image": "~/x.png"}, {"inputs": [str(outside)]},
                {"out": str(outside)}, {"dest": "up/outside.png"}, {"output": "link.png"}, {"out": ".git/hooks/pre-commit"}):
        client = _Provider()
        with pytest.raises(media.Refused, match="job's folder"):
            media.fetch("j1", {"kind": "video", "prompt": "p", "model": "m", **bad}, client=client, root=tmp_path / "root", cwd=job, conf=conf)
        assert client.posts == 0 and outside.read_bytes() == b"private"
    got = media.fetch("j2", {"kind": "music", "prompt": "p", "model": "m", "inputs": "own.png", "out": "sub/a.wav"},
                      client=_Provider(), root=tmp_path / "root", cwd=job, conf=conf)
    assert got["artifact"] == str(job / "sub/a.wav") and (job / "sub/a.wav").read_bytes() == b"WAV"


def test_download_refuses_local_and_private_addresses():
    for url in ("http://127.0.0.1/a", "http://169.254.169.254/latest/meta-data", f"http://10.0.0.{1}/a",
                "http://localhost/a", "file:///etc/passwd"):
        with pytest.raises(media.MediaError):
            media.validate_download_url(url)


def test_media_off_is_said_before_a_model_is_asked_for(tmp_path):
    with pytest.raises(media.Refused, match="media jobs are off: set media.base_url"):
        media.fetch("j", {"kind": "music", "prompt": "p"}, root=tmp_path, conf={})
