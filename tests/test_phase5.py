"""Phase 5: Groq client, agent tools, zero-shot/ReAct agent, agent loop.

Offline (no root, no network, no key):
    .venv/bin/python -m pytest tests/test_phase5.py -v -k "not net and not live" -p no:cacheprovider
`test_live_*` need GROQ_API_KEY in .env; `test_net_*` also need root.
"""
import os
import sys
from types import SimpleNamespace as NS

import httpx2
import openai
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent import llm  # noqa: E402
from agent.llm import LLMClient, LLMError, RateLimiter, estimate_tokens  # noqa: E402


# --- RateLimiter (fake clock) ------------------------------------------------------

class FakeTime:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def limiter(ft):
    return RateLimiter(rpm=25, tpm=7000, clock=ft.clock, sleep=ft.sleep)


def test_limiter_rpm():
    ft = FakeTime()
    rl = limiter(ft)
    for _ in range(25):
        rl.acquire(10)
        ft.now += 1
    assert ft.sleeps == []
    rl.acquire(10)  # 26th inside 60s: must wait until the 1st (t=1000) ages out
    assert ft.sleeps and ft.now >= 1060


def test_limiter_tpm():
    ft = FakeTime()
    rl = limiter(ft)
    rl.acquire(6000)
    rl.acquire(2000)
    assert ft.sleeps and ft.now >= 1060


def test_limiter_settle_frees():
    ft = FakeTime()
    rl = limiter(ft)
    rl.acquire(6000)
    rl.settle(6000, 1000)  # real usage was far below the conservative estimate
    rl.acquire(5000)
    assert ft.sleeps == []


def test_limiter_oversized_no_deadlock():
    ft = FakeTime()
    limiter(ft).acquire(9000)  # > whole TPM budget: admitted alone, not forever blocked
    assert ft.sleeps == []


def test_estimate_tokens():
    assert estimate_tokens([{"a": "x" * 400}], [], 1024) >= 1024 + 100


# --- LLMClient (fake create) ---------------------------------------------------------

def reply(content=None, calls=()):
    msg = NS(role="assistant", content=content, reasoning="long hidden reasoning",
             tool_calls=[NS(id=f"c{i}", type="function", function=NS(name=n, arguments=a))
                         for i, (n, a) in enumerate(calls)] or None)
    return NS(choices=[NS(message=msg)],
              usage=NS(prompt_tokens=100, completion_tokens=20, total_tokens=120))


def status_err(cls, code, headers=None):
    resp = httpx2.Response(code, headers=headers or {}, request=httpx2.Request("POST", "http://x"))
    return cls("boom", response=resp, body=None)


class FakeCreate:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def __call__(self, **kw):
        self.calls.append(kw)
        o = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(o, Exception):
            raise o
        return o


def client(create, ft=None):
    ft = ft or FakeTime()
    return LLMClient(model="m", api_key="sk-secret", create=create,
                     limiter=limiter(ft), sleep=ft.sleep), ft


def test_chat_normalizes_message():
    c, _ = client(FakeCreate(reply(calls=[("query_bgp_routes", '{"router_id": "r3"}')])))
    msg, usage = c.chat([{"role": "user", "content": "hi"}], [], "auto")
    # gpt-oss returns `reasoning`; re-sending unknown fields to Groq is an error risk.
    assert set(msg) == {"role", "content", "tool_calls"}
    assert msg["tool_calls"][0] == {"id": "c0", "type": "function",
                                    "function": {"name": "query_bgp_routes",
                                                 "arguments": '{"router_id": "r3"}'}}
    assert usage == {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


def test_chat_sends_fixed_params():
    fc = FakeCreate(reply(content="ok"))
    c, _ = client(fc)
    msg, _ = c.chat([{"role": "user", "content": "hi"}], [], "auto")
    kw = fc.calls[0]
    assert (kw["model"], kw["reasoning_effort"], kw["temperature"], kw["max_completion_tokens"]) == \
        ("m", "low", 0, 1024)
    assert "tools" not in kw  # an empty tools list is rejected by some endpoints
    assert set(msg) == {"role", "content"}


def test_retry_after_honored():
    c, ft = client(FakeCreate(status_err(openai.RateLimitError, 429, {"retry-after": "3"}),
                              reply(content="ok")))
    c.chat([{"role": "user", "content": "hi"}], [], "auto")
    assert 3.0 in ft.sleeps


def test_backoff_without_header():
    c, ft = client(FakeCreate(status_err(openai.RateLimitError, 429), reply(content="ok")))
    c.chat([{"role": "user", "content": "hi"}], [], "auto")
    assert len(ft.sleeps) == 1 and 1 <= ft.sleeps[0] <= 31


def test_backoff_on_5xx_and_connection():
    c, ft = client(FakeCreate(status_err(openai.InternalServerError, 503),
                              openai.APIConnectionError(request=httpx2.Request("POST", "http://x")),
                              reply(content="ok")))
    c.chat([{"role": "user", "content": "hi"}], [], "auto")
    assert len(ft.sleeps) == 2


def test_gives_up():
    fc = FakeCreate(status_err(openai.RateLimitError, 429))
    c, _ = client(fc)
    with pytest.raises(LLMError) as ei:
        c.chat([{"role": "user", "content": "hi"}], [], "auto")
    assert len(fc.calls) == 6  # 1 try + 5 retries
    assert "sk-secret" not in str(ei.value)


def test_400_not_retried():
    fc = FakeCreate(status_err(openai.BadRequestError, 400))
    c, _ = client(fc)
    with pytest.raises(LLMError):
        c.chat([{"role": "user", "content": "hi"}], [], "auto")
    assert len(fc.calls) == 1


def test_missing_key(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(llm, "load_dotenv", lambda *a, **k: False)  # ignore a real .env
    with pytest.raises(LLMError, match="GROQ_API_KEY not set"):
        LLMClient()


# --- Toolbox (fake probe / best_path / remediator) ------------------------------------

import json  # noqa: E402

from agent.tools import APPLY_ONLY, TOOLS, Toolbox  # noqa: E402
from gateway.remediate import H2_LAN, Remediator  # noqa: E402

BEST = {"next_hop": "10.255.0.1", "local_pref": 200, "as_path": "65002 65004"}
LOSS = {"interface": "r1-r4", "peer": "10.1.4.4", "link_up": True, "loss_pct": 20.0,
        "rtt_avg_ms": 0.05, "qdisc_dropped": 17}


class RecRemediator:
    def __init__(self, status="applied"):
        self.status, self.proposals = status, []

    def execute(self, p):
        self.proposals.append(p)
        return {"status": self.status, "reason": "fake", "t_apply": 1.0, "t_verified": 2.0}


def box(rem=None, best=BEST):
    return Toolbox(None, rem or RecRemediator(), probe=lambda net, i: dict(LOSS, interface=i),
                   best_path=lambda r, p: best)


def call(tb, name, **args):
    return tb.call(name, json.dumps(args))


def test_tool_schemas():
    assert [t["function"]["name"] for t in TOOLS] == \
        ["query_bgp_routes", "get_link_packet_loss", "apply_local_preference"]
    assert [t["function"]["name"] for t in APPLY_ONLY] == ["apply_local_preference"]


def test_tool_query_summary():
    assert call(box(), "query_bgp_routes", router_id="r3") == \
        {"router": "r3", "prefix": H2_LAN, **BEST}


def test_tool_query_bad_router():
    assert "error" in call(box(), "query_bgp_routes", router_id="r9")


def test_tool_query_no_route():
    assert call(box(best=None), "query_bgp_routes", router_id="r3") == {"error": "no route"}


def test_tool_loss_summary():
    r = call(box(), "get_link_packet_loss", interface_id="r1-r4")
    assert set(r) == {"interface", "link_up", "loss_pct", "rtt_avg_ms", "qdisc_dropped"}


@pytest.mark.parametrize("intf", ["h1-r3", "r1-r9;reboot", 7])
def test_tool_loss_bad_interface(intf):
    assert "error" in call(box(), "get_link_packet_loss", interface_id=intf)


def test_tool_apply_maps_proposal():
    rem = RecRemediator()
    r = call(box(rem), "apply_local_preference", router_id="r2", prefix=H2_LAN, preference_val=250)
    assert rem.proposals == [{"router": "r2", "prefix": H2_LAN, "local_pref": 250, "reason": "agent"}]
    assert r == {"status": "applied", "reason": "fake"}


def test_tool_apply_string_not_coerced():
    rem = Remediator(None, probe=lambda net, i: {"link_up": True, "loss_pct": 0.0})
    r = call(box(rem), "apply_local_preference", router_id="r2", prefix=H2_LAN, preference_val="250")
    assert r["status"] == "rejected"


def test_tool_bad_json_and_unknown():
    assert "error" in box().call("query_bgp_routes", "{")
    assert "error" in box().call("query_bgp_routes", "[1]")
    assert "error" in call(box(), "rm_rf", x=1)


def test_tool_extra_or_missing_arg():
    assert "error" in call(box(), "query_bgp_routes", router_id="r3", x=1)
    assert "error" in call(box(), "apply_local_preference", router_id="r2")


def test_tool_backend_exception_is_error():
    def boom(*a):
        raise RuntimeError("vtysh died")
    tb = Toolbox(None, RecRemediator(), probe=boom, best_path=boom)
    assert "error" in call(tb, "query_bgp_routes", router_id="r3")
    assert "error" in call(tb, "get_link_packet_loss", interface_id="r1-r4")
