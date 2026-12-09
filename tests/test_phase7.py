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


# --- Task 2: hooks (applied event fields, netem delay) --------------------------------

from baselines.threshold import ThresholdLoop  # noqa: E402
from faults import inject  # noqa: E402

DEGRADED = {"loss_pct": 50.0, "link_up": True, "next_hop": "10.255.0.1"}


class ExitRemediator:
    def execute(self, p):
        return {"status": "applied", "reason": "verified", "t_apply": 1.0, "t_verified": 2.0,
                "exit": "r2"}


def test_applied_event_has_proposal_and_exit():
    lp = ThresholdLoop(None, ExitRemediator(), observe=lambda: dict(DEGRADED))
    for _ in range(5):
        lp.step()
    ev = next(e for e in lp.events if e["event"] == "applied")
    assert ev["exit"] == "r2" and ev["proposal"]["router"] == "r2"


@pytest.mark.parametrize("delay, cmd", [
    (50, "tc qdisc replace dev r1-r4 root netem delay 50ms loss 5%"),
    (0, "tc qdisc replace dev r1-r4 root netem loss 5%"),  # Phase 3-6 command unchanged
])
def test_set_loss_delay_command(monkeypatch, delay, cmd):
    seen = []
    monkeypatch.setattr(inject, "netexec", lambda node, c: seen.append(c))
    inject.set_loss({"r1": object()}, "r1-r4", 5, delay_ms=delay)
    assert seen == [cmd]


def bfd_peers(router):
    from gateway.vtysh import vtysh
    return {p["peer"]: p["status"] for p in vtysh(router, "show bfd peers json", json_out=True)}


def test_net_bfd_peers_up(six_net):
    from conftest import wait_for
    try:
        inject.bfd(six_net, True)
        wait_for(lambda: bfd_peers("r1").get("10.2.14.4") == "up"
                 and bfd_peers("r2").get("10.2.25.5") == "up", timeout=15, what="bfd up")
    finally:
        inject.bfd(six_net, False)
    # Off again: other methods' runs must not get BFD's help.
    wait_for(lambda: "10.2.14.4" not in bfd_peers("r1"), timeout=15, what="bfd removed")
