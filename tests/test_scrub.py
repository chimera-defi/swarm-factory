"""A key a job prints never reaches a log or a report; an ordinary word always does."""
from swarm.app import runner
run = runner()


def test_scrub_removes_whole_keys_and_keeps_words(monkeypatch):
    monkeypatch.setattr(run, "pool_key", lambda L: L["key"])
    monkeypatch.setitem(run.R, "lanes", {"a": {"key": "local"}, "b": {"key": f"zz-{'0123456789'}abcdef"}})
    begin, end = ("-----%s RSA PRIVATE KEY-----" % w for w in ("BEGIN", "END"))
    out = run.scrub(f"local main zz-0123456789abcdef\n{begin}\nMIIbody\nmore\n{end}\nafter\n{begin}\nMIIcut")
    assert out.startswith("local main ***\n") and "\nafter\n" in out
    assert "MII" not in out and "more" not in out
