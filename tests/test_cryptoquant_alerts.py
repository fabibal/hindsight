"""Offline tests for the CryptoQuant report alerts: fake MCP server, fake model
output, no network and no credentials."""
import json

import pytest

import cryptoquant_alerts as cq
import telegram_notifications as tg


def report(n, title="Title"):
    return {"id": f"r{n}", "title": f"[0{n} December 2026] {title} {n}",
            "publishedAt": f"2026-12-0{n}T15:00:00.000Z", "content": f"Body {n}. Demand is **weak** now.",
            "link": f"https://cryptoquant.com/insights/research/r{n}"}


def reader(*outlooks):
    by_id = {f"r{n}": o for n, o in enumerate(outlooks, 1)}
    return lambda r: None if by_id[r["id"]] is None else {
        "outlook": by_id[r["id"]], "summary_hu": "Összegzés.", "quote": ""}


def run(reports, state, analyze_one, send=None):
    sent = []
    failures = cq.process(reports, state, analyze_one, send or sent.append, lambda: None)
    return sent, failures


def test_first_run_sends_only_the_newest_but_learns_the_direction():
    state = {}
    sent, failures = run([report(1), report(2), report(3)], state, reader("bullish", "bearish", "neutral"))
    assert failures == 0 and len(sent) == 1 and "Title 3" in sent[0]
    assert "IRÁNYVÁLTÁS" not in sent[0]
    assert state["direction"] == "bearish" and state["seen"] == ["r1", "r2", "r3"]


def test_flip_is_flagged_and_neutral_keeps_the_direction():
    state = {}
    run([report(1)], state, reader("bearish"))
    sent, _ = run([report(1), report(2), report(3)], state, reader("bearish", "no_call", "bullish"))
    assert len(sent) == 2
    assert "IRÁNYVÁLTÁS" not in sent[0]
    assert "IRÁNYVÁLTÁS: BEARISH → BULLISH" in sent[1]
    sent, _ = run([report(3)], state, reader("bearish", "no_call", "bullish"))
    assert sent == []


def test_failed_send_leaves_the_report_unseen():
    def broken(text):
        raise tg.SendError("down")

    state = {"seen": ["r0"]}
    _, failures = run([report(1), report(2)], state, reader("bullish", "bearish"), send=broken)
    assert failures == 1 and state["seen"] == ["r0"] and "direction" not in state


def test_retried_older_report_does_not_overwrite_a_newer_direction():
    state = {"seen": ["r0"], "direction": "bullish", "direction_at": "2026-11-01"}
    sent, failures = run([report(1), report(2)], state, reader(None, "bearish"))
    assert failures == 1 and state["seen"] == ["r0", "r2"]
    sent, _ = run([report(1), report(2)], state, reader("bullish", "bearish"))
    assert "IRÁNYVÁLTÁS" not in sent[0] and state["direction"] == "bearish"


class Response:
    def __init__(self, body, content_type="application/json", session=None):
        self.body = body.encode()
        self.headers = {"Content-Type": content_type, "Mcp-Session-Id": session}

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def server(content_type, payload, is_error=False, seen=None):
    def opener(req, timeout):
        body = json.loads(req.data)
        if seen is not None:
            seen.append((body["method"], req.get_header("Mcp-session-id"), req.get_header("Authorization")))
        if "id" not in body:
            return Response("")
        result = {} if body["method"] == "initialize" else {
            "content": [{"type": "text", "text": payload}], "isError": is_error}
        message = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}, ensure_ascii=False)
        if content_type == "text/event-stream":
            message = f"event: message\r\ndata: {message}\r\n\r\n"
        return Response(message, content_type, session="s1")

    return opener


@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
def test_fetch_reads_both_answer_formats_oldest_first(content_type):
    newest, oldest = dict(report(2), content="line separator"), report(1)
    payload = json.dumps({"0": newest, "1": oldest, "success": True}, ensure_ascii=False)
    calls = []
    rows = cq.fetch_research("k", opener=server(content_type, payload, seen=calls))
    assert [r["id"] for r in rows] == ["r1", "r2"]
    assert [c[0] for c in calls] == ["initialize", "notifications/initialized", "tools/call"]
    assert calls[2][1] == "s1" and calls[2][2] == "Bearer k"


def test_fetch_raises_on_tool_error_and_empty_answer():
    with pytest.raises(cq.FetchError):
        cq.fetch_research("k", opener=server("application/json", "rate limited", is_error=True))
    with pytest.raises(cq.FetchError):
        cq.fetch_research("k", opener=server("application/json", json.dumps({"success": False})))


class Model:
    def __init__(self, quote):
        self.text = json.dumps({"outlook": "bearish", "summary_hu": "Gyenge a kereslet.", "quote": quote})
        self.models = self

    def generate_content(self, **kwargs):
        usage = type("U", (), {"prompt_token_count": 10, "candidates_token_count": 5,
                               "thoughts_token_count": 0, "tool_use_prompt_token_count": 0})()
        return type("R", (), {"text": self.text, "usage_metadata": usage})()


def test_only_a_quote_found_in_the_report_is_kept():
    kept, i, o = cq.analyze(Model("Demand is weak now."), report(1))
    assert kept["quote"] == "Demand is weak now." and (i, o) == (10, 5)
    dropped, _, _ = cq.analyze(Model("Demand will collapse."), report(1))
    assert dropped["quote"] == ""


def test_missing_key_fails_without_touching_the_network(monkeypatch, capsys):
    monkeypatch.setattr(cq.monitor, "load_env", lambda path: None)
    monkeypatch.delenv(cq.KEY_NAME, raising=False)
    assert cq.run() == 1
    assert cq.KEY_NAME in capsys.readouterr().err
