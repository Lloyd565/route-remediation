"""Phase 7: experiment runner (telemetry, hooks, outcome attribution, campaign store).

Offline (no root, no network):
    .venv/bin/python -m pytest tests/test_phase7.py -v -k "not net" -p no:cacheprovider
`test_net_*` need root (Mininet).
"""
import os
import sys

import httpx2
import openai
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent.llm import RETRY_AFTER_CAP_S, LLMError  # noqa: E402
from test_phase5 import FakeCreate, client, reply  # noqa: E402

HI = [{"role": "user", "content": "hi"}]


def rate_limited(message, retry_after=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    resp = httpx2.Response(429, headers=headers, request=httpx2.Request("POST", "http://x"))
    return openai.RateLimitError(message, response=resp, body=None)


# --- Task 1: LLM telemetry, daily quota, retry-after cap -----------------------------

def test_calls_recorded_per_attempt():
    c, _ = client(FakeCreate(rate_limited("tokens per minute (TPM)", 1), reply(content="ok")))
    c.chat(HI, [], "auto")
    assert [x["status"] for x in c.calls] == ["429", "ok"]
    ok = c.calls[-1]
    assert (ok["prompt_tokens"], ok["completion_tokens"]) == (100, 20)
    assert all({"t", "latency_s"} <= set(x) for x in c.calls)


def test_daily_quota_no_retry():
    fc = FakeCreate(rate_limited("Rate limit reached on tokens per day (TPD): Limit 200000"))
    c, _ = client(fc)
    with pytest.raises(LLMError, match="^daily quota"):
        c.chat(HI, [], "auto")
    assert len(fc.calls) == 1  # retrying a daily limit only burns the loop's time


def test_retry_after_capped():
    c, ft = client(FakeCreate(rate_limited("tokens per minute (TPM)", 3600), reply(content="ok")))
    c.chat(HI, [], "auto")
    assert RETRY_AFTER_CAP_S == 60.0 and ft.sleeps == [60.0]


def test_per_minute_429_still_retries():
    c, _ = client(FakeCreate(rate_limited("tokens per minute (TPM)", 1), reply(content="ok")))
    msg, _ = c.chat(HI, [], "auto")
    assert msg["content"] == "ok"
