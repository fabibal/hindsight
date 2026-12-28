"""Gemini Flex tier (half price, best-effort capacity) with a standard-price fallback.

FlexClient stands in for genai.Client at the digests' call sites: every
`models.generate_content` is tried on Flex first; an API error or a timeout
repeats the same request once on the standard tier, so no post or video is lost
to missing Flex capacity. Flex calls queue for minutes, so a run may spend at
most `wait_budget_s` on them in total; after that it uses the standard tier.
"""

import sys
import time

import httpx
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from llm_support import token_usage

# Measured 2026-12-28 (19 calls): Flex answered in 64-170 s or not at all, even with
# the 15 minutes Google documents, so a longer wait only delays the fallback.
FLEX_TIMEOUT_S = 240
MIN_TIMEOUT_S = 30         # less budget than this left: do not bother queueing


class FlexClient:
    def __init__(self, client, wait_budget_s):
        self._client = client
        self._budget_s = wait_budget_s
        self.models = self               # call sites use client.models.generate_content
        self.flex_calls = self.standard_calls = 0
        self._standard_in = self._standard_out = 0

    def generate_content(self, *, model, contents, config):
        resp = self._try_flex(model, contents, config)
        if resp is None:
            resp = self._client.models.generate_content(model=model, contents=contents, config=config)
        # The response header says which tier was billed (Flex can be downgraded).
        headers = getattr(getattr(resp, "sdk_http_response", None), "headers", None) or {}
        if headers.get("x-gemini-service-tier") == "flex":
            self.flex_calls += 1
        else:
            self.standard_calls += 1
            i, o = token_usage(resp)
            self._standard_in += i
            self._standard_out += o
        return resp

    def _try_flex(self, model, contents, config):
        timeout_s = min(FLEX_TIMEOUT_S, self._budget_s)
        if timeout_s < MIN_TIMEOUT_S:
            return None
        flex = config.model_copy(update={
            "service_tier": genai_types.ServiceTier.FLEX,
            "http_options": genai_types.HttpOptions(timeout=int(timeout_s * 1000))})
        start = time.monotonic()
        try:
            return self._client.models.generate_content(model=model, contents=contents, config=flex)
        except (genai_errors.APIError, httpx.TimeoutException) as e:
            print(f"  [flex -> standard] {type(e).__name__} {getattr(e, 'code', '')}", file=sys.stderr)
            return None
        finally:
            self._budget_s -= time.monotonic() - start

    def standard_surcharge(self, input_per_1m, output_per_1m):
        """The *_PER_1M constants are Flex prices; standard costs exactly double,
        so standard-tier calls cost this much on top."""
        return (self._standard_in * input_per_1m + self._standard_out * output_per_1m) / 1e6

    def tier_counts(self):
        """Fields for this run's cost_log row."""
        return {"flex_calls": self.flex_calls, "standard_calls": self.standard_calls}
