"""Boxes stop at the first 429 or 403 and come back by themselves (operator, 23 Dec): one read after a wait that doubles."""
import io, urllib.error, urllib.request
import pytest
from swarm.boxes import agent37 as a37
from swarm.core import settings


@pytest.fixture
def provider(monkeypatch):
    p = {"now": 1_000_000.0, "code": 200, "calls": 0}
    def urlopen(req, timeout=0):
        p["calls"] += 1
        if p["code"] == 0: raise OSError("no route")
        if p["code"] != 200: raise urllib.error.HTTPError("u", p["code"], "no", {}, io.BytesIO(b"{}"))
        r = io.BytesIO(b'{"balance_usd": 5}'); r.status = 200
        return r
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(a37.time, "time", lambda: p["now"])
    monkeypatch.setattr(a37.time, "sleep", lambda s: None)
    monkeypatch.setattr(a37, "_KEY", "testkey"); monkeypatch.setattr(a37, "cfg", lambda k: settings.SETTINGS["agent37." + k][0])
    monkeypatch.setattr(a37, "HALT", [""]); monkeypatch.setattr(a37, "_bal", {"at": p["now"], "usd": 5.0})
    monkeypatch.setattr(a37, "REFUSED", {"why": "", "until": 0.0, "wait": 0.0})
    return p


def refuse(p, code):
    p["code"] = code
    with pytest.raises(RuntimeError): a37._call("POST", f"{a37.CONTROL}/v1/instances")


@pytest.mark.parametrize("code", [429, 403])
def test_boxes_come_back_after_the_wait(provider, code):
    refuse(provider, code); refuse(provider, code)   # the second was already on its way: same refusal
    assert a37.REFUSED["wait"] == 1800
    n = provider["calls"]; provider["now"] += 1799
    assert not a37.available() and provider["calls"] == n   # nothing is called during the wait
    provider.update(now=provider["now"] + 2, code=200)
    assert a37.available() and provider["calls"] == n + 1


def test_the_wait_doubles_while_refused_and_starts_over_later(provider):
    refuse(provider, 429); waits = []
    for _ in range(5):
        provider["now"] = a37.REFUSED["until"] + 1
        assert not a37.available(); waits.append(a37.REFUSED["wait"] / 60)
    assert waits == [60, 120, 240, 360, 360]
    provider.update(now=a37.REFUSED["until"] + 1, code=200); assert a37.available()
    refuse(provider, 403); assert a37.REFUSED["wait"] == 6 * 3600   # billing answers but creating is still refused
    provider.update(now=a37.REFUSED["until"] + 1, code=200); assert a37.available()
    provider["now"] += 7 * 3600; refuse(provider, 429); assert a37.REFUSED["wait"] == 1800


def test_no_answer_keeps_the_stop_and_a_low_balance_is_not_lifted(provider):
    refuse(provider, 429); provider.update(now=a37.REFUSED["until"] + 1, code=0)
    n = provider["calls"]
    assert not a37.available() and not a37.available() and provider["calls"] == n + 1
    a37.HALT[0] = "balance $0.01 <= $0.05"; provider.update(now=provider["now"] + 9e4, code=200)
    assert not a37.available()


def test_a_refused_balance_read_stops_boxes_at_once(provider):
    provider.update(now=provider["now"] + 3601, code=403)
    assert not a37.available() and "403" in a37.HALT[0]


@pytest.mark.parametrize("stop", ["refused", "balance $0.01 <= $0.05"])
def test_a_stop_set_during_the_look_stays(provider, monkeypatch, stop):
    refuse(provider, 429); provider.update(now=a37.REFUSED["until"] + 1, code=200)
    def look(*a, **k):
        if stop == "refused": a37.refused("HTTP 403 on POST /instances")
        else: a37.HALT[0] = stop
        return 200, {}
    monkeypatch.setattr(a37, "_call", look)
    assert not a37.available() and a37.HALT[0] == ("HTTP 403 on POST /instances" if stop == "refused" else stop)


def test_a_refusal_never_hides_a_low_balance_stop(provider):
    a37.HALT[0] = "balance $0.01 <= $0.05"; refuse(provider, 429)
    assert a37.HALT[0].startswith("balance")
