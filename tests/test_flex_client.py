import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types

import flex_client
from flex_client import FlexClient

CONFIG = genai_types.GenerateContentConfig(max_output_tokens=10)


def _resp(tier):
    return SimpleNamespace(
        text=json.dumps({}), sdk_http_response=SimpleNamespace(headers={"x-gemini-service-tier": tier}),
        usage_metadata=SimpleNamespace(prompt_token_count=1_000_000, tool_use_prompt_token_count=0,
                                       candidates_token_count=100_000, thoughts_token_count=0))


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(flex_client.time, "sleep", slept.append)
    return slept


def _client(*results, budget=3600):
    call = Mock(side_effect=list(results))
    return FlexClient(SimpleNamespace(models=SimpleNamespace(generate_content=call)), budget), call


def _go(client):
    return client.models.generate_content(model="m", contents="c", config=CONFIG)


def _unavailable():
    return genai_errors.ServerError(503, {"error": {"message": "busy", "status": "UNAVAILABLE"}})


def test_flex_success_is_one_call_without_surcharge():
    client, call = _client(_resp("flex"))
    _go(client)
    sent = call.call_args.kwargs["config"]
    assert sent.service_tier == genai_types.ServiceTier.FLEX
    assert sent.http_options.timeout == 240_000
    assert CONFIG.service_tier is None and CONFIG.http_options is None      # caller's config untouched
    assert client.tier_counts() == {"flex_calls": 1, "standard_calls": 0}
    assert client.standard_surcharge(0.75, 3.75) == 0


def test_503_is_retried_on_flex(sleeps):
    client, call = _client(_unavailable(), _unavailable(), _resp("flex"))
    _go(client)
    assert call.call_count == 3 and sleeps == [10, 30]
    assert all(c.kwargs["config"].service_tier == genai_types.ServiceTier.FLEX for c in call.call_args_list)
    assert client.tier_counts() == {"flex_calls": 1, "standard_calls": 0}


def test_persistent_503_falls_back_to_standard(sleeps, capsys):
    client, call = _client(_unavailable(), _unavailable(), _unavailable(), _resp("standard"))
    _go(client)
    assert call.call_count == 4 and call.call_args.kwargs["config"] is CONFIG
    assert client.tier_counts() == {"flex_calls": 0, "standard_calls": 1}
    assert capsys.readouterr().err.count("[flex -> standard]") == 1


def test_no_503_retry_without_budget_for_pause_and_call(sleeps):
    client, call = _client(_unavailable(), _resp("standard"), budget=35)
    _go(client)
    assert call.call_count == 2 and sleeps == []


@pytest.mark.parametrize("error", [genai_errors.ServerError(504, {"error": {"message": "deadline"}}),
                                   httpx.ReadTimeout("slow")])
def test_other_flex_failure_is_repeated_once_at_standard_price(error, sleeps):
    client, call = _client(error, _resp("standard"))
    assert _go(client) is not None
    assert call.call_count == 2 and call.call_args.kwargs["config"] is CONFIG and sleeps == []
    assert client.tier_counts() == {"flex_calls": 0, "standard_calls": 1}
    assert client.standard_surcharge(0.75, 3.75) == pytest.approx(0.75 + 0.375)


def test_standard_failure_reaches_the_call_site():
    client, _ = _client(*[_unavailable()] * 4)
    with pytest.raises(genai_errors.APIError):
        _go(client)


def test_downgraded_flex_request_is_priced_as_standard():
    client, _ = _client(_resp("standard"))
    _go(client)
    assert client.tier_counts() == {"flex_calls": 0, "standard_calls": 1}


def test_spent_wait_budget_goes_straight_to_standard(monkeypatch):
    clock = iter([0, 80])                       # the one Flex attempt takes 80 s
    monkeypatch.setattr(flex_client.time, "monotonic", lambda: next(clock))
    client, call = _client(httpx.ReadTimeout("slow"), _resp("standard"), _resp("standard"), budget=100)
    _go(client)
    assert call.call_args_list[0].kwargs["config"].http_options.timeout == 100_000
    _go(client)                                 # 20 s left: no Flex attempt
    assert call.call_count == 3 and call.call_args.kwargs["config"] is CONFIG
