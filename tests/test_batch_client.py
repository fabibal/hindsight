import threading
from types import SimpleNamespace as NS

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types

import batch_client
from batch_client import BatchClient

SCHEMA = {"type": "object", "required": ["levels"], "additionalProperties": False, "properties": {
    "levels": {"type": "array", "items": {"type": "object", "required": ["kind"], "properties": {
        "kind": {"type": "string", "enum": ["support", "other"]}, "high": {"type": ["number", "null"]}}}}}}
CONFIG = genai_types.GenerateContentConfig(system_instruction="Read the post.", response_json_schema=SCHEMA)
USAGE = NS(prompt_token_count=1_000_000, tool_use_prompt_token_count=0,
           candidates_token_count=100_000, thoughts_token_count=0)
RESP = NS(usage_metadata=USAGE)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(batch_client.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(batch_client.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def _job(state, response=None, error=None):
    return NS(name="batches/1", state=NS(name=f"JOB_STATE_{state}"), error=None,
              dest=NS(inlined_responses=[NS(response=response, error=error)]))


class Gemini:
    """Fake genai.Client: `states` are the job as seen by create, then by each get."""
    def __init__(self, *states, standard=RESP):
        self.states, self.standard, self.created, self.cancelled, self.direct = list(states), standard, [], [], []
        self.batches = NS(create=self._create, get=lambda name: self._next(),
                          cancel=lambda name: self.cancelled.append(name))
        self.models = NS(generate_content=self._direct)

    def _next(self):
        s = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(s, Exception):
            raise s
        return s

    def _create(self, **kw):
        self.created.append(kw)
        return self._next()

    def _direct(self, **kw):
        self.direct.append(kw)
        if isinstance(self.standard, Exception):
            raise self.standard
        return self.standard


def _go(client):
    return client.models.generate_content(model="m", contents="c", config=CONFIG)


def _api_error(code=503):
    return genai_errors.ServerError(code, {"error": {"message": "busy", "status": "UNAVAILABLE"}})


def test_finished_job_is_returned_without_surcharge():
    answer = NS(text='{"levels": []}')
    g = Gemini(_job("PENDING"), _job("RUNNING"), _job("SUCCEEDED", answer))
    client = BatchClient(g, 3600)
    assert _go(client) is answer
    (request,) = g.created[0]["src"]
    assert g.created[0]["model"] == "m" and request["contents"] == "c"
    # Batch garbles response_json_schema; it only honours response_schema.
    sent = request["config"]
    assert sent.response_json_schema is None and sent.system_instruction == "Read the post."
    level = sent.response_schema.properties["levels"].items
    assert sent.response_schema.required == ["levels"] and level.required == ["kind"]
    assert level.properties["kind"].enum == ["support", "other"] and level.properties["high"].nullable
    assert CONFIG.response_json_schema is SCHEMA and CONFIG.response_schema is None
    assert g.direct == [] and g.cancelled == []
    assert client.tier_counts() == {"batch_calls": 1, "standard_calls": 0}
    assert client.standard_surcharge(0.75, 3.75) == 0


@pytest.mark.parametrize("states, cancelled", [
    ([_api_error()], []),                                          # not accepted
    ([_job("FAILED")], []),
    ([_job("EXPIRED")], []),
    ([_job("SUCCEEDED", None, "bad request")], []),                # the one request failed
    ([_job("PENDING"), httpx.ReadTimeout("net")], ["batches/1"]),  # lost sight of it
    ([_job("RUNNING")], ["batches/1"]),                            # never finishes
])
def test_any_batch_failure_is_repeated_once_at_standard_price(states, cancelled, capsys):
    g = Gemini(*states)
    client = BatchClient(g, 3 * 3600)
    assert _go(client) is RESP
    assert g.direct == [{"model": "m", "contents": "c", "config": CONFIG}] and g.cancelled == cancelled
    assert client.tier_counts() == {"batch_calls": 0, "standard_calls": 1}
    assert client.standard_surcharge(0.75, 3.75) == pytest.approx(0.75 + 0.375)
    assert capsys.readouterr().err.count("[batch -> standard]") == 1


@pytest.mark.parametrize("text", ["[]", "{}", "not json", None])
def test_batch_answer_that_breaks_the_schema_is_repeated_at_standard_price(text):
    g = Gemini(_job("SUCCEEDED", NS(text=text, usage_metadata=USAGE)))
    client = BatchClient(g, 3600)
    assert _go(client) is RESP
    assert g.direct == [{"model": "m", "contents": "c", "config": CONFIG}] and g.cancelled == []
    assert client.tier_counts() == {"batch_calls": 0, "standard_calls": 1}
    assert client.standard_surcharge(0.75, 3.75) == pytest.approx(2 * (0.75 + 0.375))    # both were billed


def test_standard_failure_reaches_the_call_site():
    with pytest.raises(genai_errors.APIError):
        _go(BatchClient(Gemini(_api_error(), standard=_api_error()), 3600))


def test_slow_job_is_given_up_after_the_job_limit(clock):
    _go(BatchClient(Gemini(_job("RUNNING")), 10 * 3600))
    assert clock[0] == batch_client.JOB_WAIT_S


def test_run_budget_caps_the_wait_and_then_skips_batch(clock):
    g = Gemini(_job("RUNNING"))
    client = BatchClient(g, 900)
    _go(client)
    assert clock[0] == 900
    _go(client)
    assert len(g.created) == 1 and len(g.direct) == 2


def test_counts_are_right_from_several_threads():
    client = BatchClient(Gemini(_api_error()), 3600)
    ts = [threading.Thread(target=_go, args=(client,)) for _ in range(20)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert client.standard_calls == 20
    assert client.standard_surcharge(1, 0) == pytest.approx(20)
