"""Gemini Batch API (half price, asynchronous) with a standard-price fallback.

BatchClient stands in for genai.Client at the digests' call sites: every
`models.generate_content` becomes a one-request batch job that is polled until it
is done. A failed or too slow job is cancelled and the same request is repeated
once at the standard price, so no post or video is lost to a slow batch queue.
The Batch API garbles response_json_schema (measured 2026-12-31: a bare list instead
of {"levels": [...]}, views without btc_levels) but honours the same schema passed as
response_schema, so batch requests carry that; an answer that still breaks the schema
counts as a failed job.
Once the run is `wait_budget_s` old, every call goes straight to standard.

Replaced the Flex tier (same price) on 2026-12-31: Flex answered only 35 of 144
calls, and never one with a video. Safe to call from several threads.
"""

import sys
import threading
import time

import httpx
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from llm_support import parse_response, token_usage

JOB_WAIT_S = 30 * 60       # first jobs took 2 minutes; Google only promises 24 hours
MIN_WAIT_S = 60            # less than this left of the run's budget: do not queue
POLL_S = 10
_FAILED = {"JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"}


def _batch_config(config):
    schema = genai_types.Schema.from_json_schema(
        json_schema=genai_types.JSONSchema.model_validate(config.response_json_schema))
    return config.model_copy(update={"response_json_schema": None, "response_schema": schema})


class BatchClient:
    def __init__(self, client, wait_budget_s):
        self._client = client
        self._deadline = time.monotonic() + wait_budget_s
        self._lock = threading.Lock()
        self.models = self               # call sites use client.models.generate_content
        self.batch_calls = self.standard_calls = 0
        self._extra_in = self._extra_out = 0

    def generate_content(self, *, model, contents, config):
        resp = self._try_batch(model, contents, config)
        if resp is not None:
            with self._lock:
                self.batch_calls += 1
            return resp
        resp = self._client.models.generate_content(model=model, contents=contents, config=config)
        with self._lock:
            self.standard_calls += 1
        self._add_extra(resp)
        return resp

    def _add_extra(self, resp):
        """One more batch price for these tokens: a standard call costs two (the call
        site books one), an unusable batch answer costs one (nobody books it)."""
        i, o = token_usage(resp)
        with self._lock:
            self._extra_in += i
            self._extra_out += o

    def _try_batch(self, model, contents, config):
        give_up = min(time.monotonic() + JOB_WAIT_S, self._deadline)
        if give_up - time.monotonic() < MIN_WAIT_S:
            return None
        job = None
        try:
            job = self._client.batches.create(model=model, src=[{"contents": contents, "config": _batch_config(config)}])
            while time.monotonic() < give_up:
                state = job.state.name
                if state == "JOB_STATE_SUCCEEDED":
                    item = job.dest.inlined_responses[0]
                    if item.response is None:
                        reason = f"request error: {item.error}"
                    elif parse_response(item.response, config.response_json_schema) is None:
                        reason = "answer breaks the schema"
                        self._add_extra(item.response)
                    else:
                        return item.response
                    break
                if state in _FAILED:
                    reason = f"{state} {job.error or ''}"
                    break
                time.sleep(POLL_S)
                job = self._client.batches.get(name=job.name)
            else:
                reason = "too slow"
                self._cancel(job)
        except (genai_errors.APIError, httpx.HTTPError) as e:
            reason = f"{type(e).__name__} {getattr(e, 'code', '')}"
            if job is not None:
                self._cancel(job)
        print(f"  [batch -> standard] {reason}", file=sys.stderr)
        return None

    def _cancel(self, job):
        """Best effort, so an abandoned job is not billed on top of the standard call."""
        try:
            self._client.batches.cancel(name=job.name)
        except (genai_errors.APIError, httpx.HTTPError) as e:
            print(f"  [batch cancel failed] {type(e).__name__}", file=sys.stderr)

    def standard_surcharge(self, input_per_1m, output_per_1m):
        """The *_PER_1M constants are Batch prices; standard costs exactly double, so
        standard-price calls (and unusable batch answers) cost this much on top."""
        return (self._extra_in * input_per_1m + self._extra_out * output_per_1m) / 1e6

    def tier_counts(self):
        """Fields for this run's cost_log row."""
        return {"batch_calls": self.batch_calls, "standard_calls": self.standard_calls}
