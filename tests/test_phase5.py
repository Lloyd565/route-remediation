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
        ("m", "medium", 0, 1024)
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
    rem = Remediator(None, probe=lambda net, i: {"link_up": True, "loss_pct": 0.0},
                     lps=lambda: {"r1": 200, "r2": 100})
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


# --- Agent episodes (scripted LLM) ----------------------------------------------------

from agent.agent import SYSTEM_PROMPT, Agent  # noqa: E402

ANOM = {"kind": "degraded", "signals": {"loss_pct": 20.0, "link_up": True, "next_hop": "10.255.0.1"},
        "state": "NORMAL"}


def tc(name, i=0, **args):
    return {"id": f"call{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def say(*calls, content=None):
    m = {"role": "assistant", "content": content}
    if calls:
        m["tool_calls"] = list(calls)
    return m


APPLY = dict(router_id="r2", prefix=H2_LAN, preference_val=300)


class ScriptedLLM:
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, tools, tool_choice="auto"):
        self.seen.append({"messages": [dict(m) for m in messages], "tools": tools,
                          "tool_choice": tool_choice})
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return r, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


class SeqRemediator(RecRemediator):
    def __init__(self, *statuses):
        super().__init__()
        self.statuses = list(statuses)

    def execute(self, p):
        self.status = self.statuses.pop(0)
        return super().execute(p)


def test_zeroshot_one_request():
    llm_ = ScriptedLLM(say(tc("apply_local_preference", **APPLY)))
    r = Agent(llm_, box(), mode="zeroshot").handle(ANOM)
    assert r["requests"] == 1 and r["last_status"] == "applied"
    assert r["applied"] == {"router": "r2", "prefix": H2_LAN, "local_pref": 300, "reason": "agent"}
    assert llm_.seen[0]["tool_choice"] == "required" and llm_.seen[0]["tools"] == APPLY_ONLY
    # Context was gathered by code, not by the model: r3's best path is in the prompt.
    assert "10.255.0.1" in llm_.seen[0]["messages"][1]["content"]


def test_zeroshot_text_reply_is_no_action():
    r = Agent(ScriptedLLM(say(content="I think...")), box(), mode="zeroshot").handle(ANOM)
    assert (r["requests"], r["last_status"], r["applied"]) == (1, "no_action", None)


def test_zeroshot_rejected_is_not_retried():
    llm_ = ScriptedLLM(say(tc("apply_local_preference", **APPLY)))
    r = Agent(llm_, box(SeqRemediator("rejected")), mode="zeroshot").handle(ANOM)
    assert (r["requests"], r["last_status"], r["applied"]) == (1, "rejected", None)


def test_react_query_loss_apply():
    llm_ = ScriptedLLM(say(tc("query_bgp_routes", router_id="r3")),
                       say(tc("get_link_packet_loss", interface_id="r1-r4")),
                       say(tc("apply_local_preference", **APPLY)))
    r = Agent(llm_, box(), mode="react").handle(ANOM)
    assert (r["requests"], r["steps"], r["last_status"]) == (3, 3, "applied")
    assert (r["prompt_tokens"], r["completion_tokens"]) == (30, 15)
    assert llm_.seen[0]["tools"] == TOOLS and llm_.seen[0]["tool_choice"] == "auto"


def test_react_retry_after_reject():
    llm_ = ScriptedLLM(say(tc("apply_local_preference", **APPLY)),
                       say(tc("apply_local_preference", **APPLY)))
    r = Agent(llm_, box(SeqRemediator("rejected", "applied")), mode="react").handle(ANOM)
    assert r["last_status"] == "applied" and r["requests"] == 2
    # The model saw why the first try failed.
    tool_msgs = [m for m in llm_.seen[1]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_msgs[-1]["content"])["status"] == "rejected"


def test_react_max_steps():
    llm_ = ScriptedLLM(say(tc("query_bgp_routes", router_id="r3")))
    r = Agent(llm_, box(), mode="react", max_steps=5).handle(ANOM)
    assert (r["requests"], r["last_status"], r["applied"]) == (5, "no_action", None)


def test_react_text_reply_ends():
    r = Agent(ScriptedLLM(say(content="nothing to do")), box(), mode="react").handle(ANOM)
    assert (r["requests"], r["last_status"]) == (1, "no_action")


def test_llm_error():
    r = Agent(ScriptedLLM(LLMError("gave up")), box(), mode="react").handle(ANOM)
    assert r["last_status"] == "llm_error" and r["requests"] == 0


def test_parallel_calls_all_answered():
    llm_ = ScriptedLLM(say(tc("apply_local_preference", 0, **APPLY), tc("apply_local_preference", 1, **APPLY)))
    rem = RecRemediator()
    r = Agent(llm_, box(rem), mode="react").handle(ANOM)
    tool_msgs = [m for m in r["transcript"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call0", "call1"]
    assert json.loads(tool_msgs[1]["content"]) == {"error": "episode finished"}
    assert len(rem.proposals) == 1


def test_prompt_does_not_leak_baseline():
    assert "250" not in SYSTEM_PROMPT and "10.0.2.0/24" in SYSTEM_PROMPT


# --- AgentLoop (fake agent, fake observe/clock) ----------------------------------------

from agent.loop import AGENT_RETRY_S, AgentLoop  # noqa: E402


class FakeAgent:
    def __init__(self, *applied):
        self.applied, self.calls = list(applied), []
        self.mode = "react"

    def handle(self, anomaly):
        self.calls.append(anomaly)
        a = self.applied.pop(0)
        return {"mode": "react", "applied": a, "last_status": "applied" if a else "no_action",
                "steps": 2, "requests": 2, "prompt_tokens": 100, "completion_tokens": 20,
                "latency_s": 0.5, "transcript": [{"role": "system", "content": "x"}]}


def agent_loop(agent, sigs, clock=lambda: 0.0):
    it = iter(sigs)
    return AgentLoop(None, RecRemediator(), agent, observe=lambda: next(it), clock=clock)


BAD = {"loss_pct": 50.0, "link_up": True, "next_hop": "10.255.0.1"}
GOOD_ON_BACKUP = {"loss_pct": 0.0, "link_up": True, "next_hop": "10.255.0.2"}


def test_agentloop_state_from_exit():
    fa = FakeAgent({"router": "r2", "prefix": H2_LAN, "local_pref": 400, "reason": "agent"},
                   {"router": "r2", "prefix": H2_LAN, "local_pref": 50, "reason": "agent"})
    lp = agent_loop(fa, [BAD, BAD] + [GOOD_ON_BACKUP] * 3)
    lp.step(); lp.step()  # noqa: E702
    assert lp.state == "DEGRADED"  # r2 lp 400 beats r1's 200: label "agent" says nothing
    assert fa.calls[0]["kind"] == "degraded" and fa.calls[0]["signals"] == BAD
    lp.step(); lp.step(); lp.step()  # noqa: E702
    assert lp.state == "NORMAL" and fa.calls[1]["kind"] == "recovered"


def test_agentloop_state_follows_verified_exit():
    # Live run: after failover (r2 300), the agent "reverted" with r1 lp 200. That is a
    # no-op (egress stays on r2), yet the baseline guess said r1 and the loop went NORMAL.
    rem = RecRemediator()
    fa = FakeAgent({"router": "r1", "prefix": H2_LAN, "local_pref": 200, "reason": "agent"})
    lp = AgentLoop(None, rem, fa, observe=lambda: GOOD_ON_BACKUP, clock=lambda: 0.0)
    lp.state = "DEGRADED"
    rem.last_result = {"status": "applied", "t_apply": 1.0, "t_verified": 2.0, "exit": "r2"}
    for _ in range(5):
        lp.step()
    assert fa.calls and lp.state == "DEGRADED"


def test_agentloop_no_recall_within_retry():
    now = [0.0]
    fa = FakeAgent(None, None)
    lp = agent_loop(fa, [BAD] * 10, clock=lambda: now[0])
    lp.step(); lp.step()  # noqa: E702  -> episode 1, nothing applied
    assert len(fa.calls) == 1
    now[0] = AGENT_RETRY_S - 1
    lp.step()
    assert len(fa.calls) == 1  # violation persists, but no quota burn
    now[0] = AGENT_RETRY_S + 1
    lp.step()
    assert len(fa.calls) == 2


def test_agentloop_logs_agent_event():
    fa = FakeAgent({"router": "r2", "prefix": H2_LAN, "local_pref": 400, "reason": "agent"})
    lp = agent_loop(fa, [BAD, BAD])
    lp.step(); lp.step()  # noqa: E702
    ev = next(e for e in lp.events if e["event"] == "agent")
    assert {"mode", "requests", "steps", "prompt_tokens", "completion_tokens", "latency_s",
            "last_status"} <= set(ev) and "transcript" not in ev
    assert lp.episodes[-1]["transcript"]
    assert [e["event"] for e in lp.events] == ["detected", "agent", "applied"]


# --- live Groq (skipped without a key) -------------------------------------------------

import contextlib  # noqa: E402
import threading  # noqa: E402

from dotenv import load_dotenv  # noqa: E402

from gateway.vtysh import get_best_path  # noqa: E402

load_dotenv()
live = pytest.mark.skipif(not os.environ.get("GROQ_API_KEY"), reason="GROQ_API_KEY not set (.env)")

FAKE_LOSS = {"r1-r4": dict(LOSS, interface="r1-r4", loss_pct=20.0),
             "r2-r5": dict(LOSS, interface="r2-r5", loss_pct=0.0, qdisc_dropped=0)}


class CheckingRemediator(Remediator):
    """Real rule_check, fake apply: shows what the live model would have done."""

    def __init__(self):
        super().__init__(None, probe=lambda net, i: FAKE_LOSS[i], lps=lambda: {"r1": 200, "r2": 100})
        self.checked = []

    def execute(self, p):
        ok, why = self.rule_check(p)
        self.checked.append((p, ok, why))
        return {"status": "applied" if ok else "rejected", "reason": why,
                "t_apply": None, "t_verified": None}


def report(r):
    print(f"\n  mode={r['mode']} status={r['last_status']} applied={r['applied']} "
          f"requests={r['requests']} tokens={r['prompt_tokens']}+{r['completion_tokens']} "
          f"latency={r['latency_s']}s")


@live
@pytest.mark.parametrize("mode", ["zeroshot", "react"])
def test_live_fake_net(mode):
    rem = CheckingRemediator()
    tb = Toolbox(None, rem, probe=lambda net, i: dict(FAKE_LOSS[i]), best_path=lambda r, p: BEST)
    r = Agent(LLMClient(), tb, mode=mode).handle(ANOM)
    report(r)
    for p, ok, why in rem.checked:
        print(f"  proposal {p} -> {ok} {why}")
    assert r["last_status"] == "applied" and any(ok for _, ok, _ in rem.checked)
    # The intent for "primary degraded" is egress via r2.
    from gateway.remediate import expected_exit
    assert expected_exit(r["applied"]) == "r2"


# --- root + live Groq: real network, real faults ----------------------------------------

def reset_edges():
    """The agent may touch r1 or r2: clear both remediation slots (seq 5)."""
    from conftest import wait_for
    from gateway.vtysh import vtysh
    for r, rm in (("r1", "ISP-A-IN"), ("r2", "ISP-B-IN")):
        with contextlib.suppress(Exception):
            vtysh(r, "configure terminal", f"no route-map {rm} permit 5", "end")
        vtysh(r, "clear bgp ipv4 unicast * soft in")
    wait_for(lambda: (get_best_path("r3", H2_LAN) or {}).get("next_hop") == "10.255.0.1",
             timeout=15, what="baseline primary path")


@live
@pytest.mark.parametrize("mode", ["react", "zeroshot"])
def test_net_live_agent_loss_ramp(six_net, mode):
    from conftest import wait_for
    from faults import inject
    reset_edges()
    rem = Remediator(six_net)
    lp = AgentLoop(six_net, rem, Agent(LLMClient(), Toolbox(six_net, rem), mode=mode))
    stop, stop_ramp = threading.Event(), threading.Event()
    t = threading.Thread(target=lp.run, args=(stop,), daemon=True)
    t.start()
    ramp = threading.Thread(target=inject.loss_ramp, args=(six_net,),
                            kwargs={"hold_s": 6, "stop": stop_ramp}, daemon=True)
    ramp.start()

    def nh_():
        return (get_best_path("r3", H2_LAN) or {}).get("next_hop")
    try:
        wait_for(lambda: lp.state == "DEGRADED" and nh_() == "10.255.0.2", timeout=120, what="failover")
        stop_ramp.set()
        ramp.join(10)
        inject.clear_loss(six_net, "r1-r4")
        wait_for(lambda: lp.state == "NORMAL" and nh_() == "10.255.0.1", timeout=120, what="revert")
    finally:
        stop_ramp.set()
        inject.clear_loss(six_net, "r1-r4")
        stop.set()
        t.join(30)
        for e in lp.events:
            print(f"    {e['event']:<10} {e['state']:<9} "
                  f"{ {k: e[k] for k in ('last_status', 'requests', 'latency_s', 'applied') if k in e} }")
        reset_edges()
    reqs = sum(ep["requests"] for ep in lp.episodes)
    toks = sum(ep["prompt_tokens"] + ep["completion_tokens"] for ep in lp.episodes)
    print(f"  {mode}: episodes={len(lp.episodes)} requests={reqs} tokens={toks}")
    assert reqs <= 15


def test_net_second_incident_after_r1_raised(six_net):
    """Agent reverts by RAISING r1. A later failover must be predicted from the live
    lps: with baseline assumptions, r2 lp 300 was predicted to win (it ties r1's 300 or
    loses to 400) and got rolled back; now the prediction matches what BGP does."""
    from gateway.remediate import read_edge_lps
    reset_edges()
    ok = lambda net, i: {"link_up": True, "loss_pct": 0.0}  # noqa: E731

    def run(router, lp):  # fresh Remediator per step: no cooldown between steps
        res = Remediator(six_net, probe=ok).execute(
            {"router": router, "prefix": H2_LAN, "local_pref": lp, "reason": "t"})
        nh = (get_best_path("r3", H2_LAN) or {}).get("next_hop")
        print(f"  {router} lp {lp}: {res['status']} exit={res['exit']} nh={nh} lps={read_edge_lps()}")
        return res, nh
    try:
        res, nh = run("r2", 300)                  # incident 1: failover
        assert (res["status"], res["exit"], nh) == ("applied", "r2", "10.255.0.2")
        assert read_edge_lps() == {"r1": 200, "r2": 300}
        res, nh = run("r1", 400)                  # agent-style revert: raise r1
        assert (res["status"], res["exit"], nh) == ("applied", "r1", "10.255.0.1")
        res, nh = run("r2", 300)                  # incident 2: 300 < r1's 400
        assert (res["status"], res["exit"], nh) == ("applied", "r1", "10.255.0.1")
        res, nh = run("r2", 500)                  # outbids r1: real failover
        assert (res["status"], res["exit"], nh) == ("applied", "r2", "10.255.0.2")
    finally:
        reset_edges()


# --- review fixes -------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [NS(choices=[], usage=None),
                                 NS(choices=[NS(message=NS(content="x", tool_calls=None))], usage=None)])
def test_chat_malformed_response_is_llmerror(bad):
    c, _ = client(FakeCreate(bad))
    with pytest.raises(LLMError, match="malformed"):
        c.chat([{"role": "user", "content": "hi"}], [], "auto")


def test_chat_response_validation_error_is_llmerror():
    err = openai.APIResponseValidationError(
        httpx2.Response(200, request=httpx2.Request("POST", "http://x")), body=None)
    c, _ = client(FakeCreate(err))
    with pytest.raises(LLMError):
        c.chat([{"role": "user", "content": "hi"}], [], "auto")


def test_llm_error_reason_kept():
    r = Agent(ScriptedLLM(LLMError("HTTP 401: invalid api key")), box(), mode="react").handle(ANOM)
    assert r["last_status"] == "llm_error" and "401" in r["error"]


def test_agentloop_survives_agent_exception():
    class Exploding:
        mode = "react"

        def handle(self, anomaly):
            raise RuntimeError("bug")
    lp = agent_loop(Exploding(), [BAD, BAD])
    lp.step(); lp.step()  # noqa: E702
    ev = next(e for e in lp.events if e["event"] == "agent")
    assert ev["last_status"] == "error" and "bug" in ev["error"] and lp.state == "NORMAL"
