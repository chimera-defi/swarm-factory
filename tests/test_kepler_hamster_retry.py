from swarm.boxes import hamster


def test_hamster_transient_model_failure_retries_once_in_same_ask(monkeypatch):
    def failed(retryable=True):
        return {"status": "failed", "invocationId": "i1",
                "error": {"failure": {"code": "model_call_unavailable", "retryable": retryable}}}
    calls = []
    def call(tool, args):
        calls.append((tool, args["path"]))
        if tool == "create":
            return failed()
        return {"status": "completed", "result": {"text": "VERDICT: land"}}
    monkeypatch.setattr(hamster.time, "sleep", lambda _: None)
    assert hamster.ask(call, "review") == (0, "VERDICT: land")
    assert [t for t, _ in calls] == ["create", "message"]
    assert calls[-1][1].startswith("discovery/i1?key=")

    for retryable, expected in [(False, ["create"]), (True, ["create", "message"])]:
        attempts = []
        def call(tool, args):
            attempts.append(tool)
            return failed(retryable)
        assert hamster.ask(call, "review")[0] == 1
        assert attempts == expected
