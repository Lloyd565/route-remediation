"""Phase 6: local SLM (Ollama) behind the same Agent, tools and pipeline.

Offline (no server, no root, no key):
    .venv/bin/python -m pytest tests/test_phase6.py -v -k "not slm" -p no:cacheprovider
`test_slm_*` need `ollama serve` with the model pulled; `test_net_slm_*` also need root.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent.llm import LOCAL_URL, LLMClient, make_llm  # noqa: E402
from test_phase5 import FakeCreate, reply  # noqa: E402


def sent_kwargs(c):
    c.chat([{"role": "user", "content": "hi"}], [], "auto")
    return c.create.calls[0]


def test_local_backend_config(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)  # local must not need it
    monkeypatch.delenv("LOCAL_LLM_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    c = make_llm("local")
    assert c.model == "qwen2.5:3b" and c.base_url == LOCAL_URL


def test_local_env_overrides(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen2.5:1.5b")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://127.0.0.1:9999/v1")
    c = make_llm("local")
    assert (c.model, c.base_url) == ("qwen2.5:1.5b", "http://127.0.0.1:9999/v1")


def test_local_request_has_no_reasoning_effort():
    # Ollama answers 400 "does not support thinking" if it is sent (measured).
    kw = sent_kwargs(LLMClient(create=FakeCreate(reply(content="ok")), reasoning_effort=None))
    assert "reasoning_effort" not in kw


def test_groq_request_unchanged():
    kw = sent_kwargs(LLMClient(create=FakeCreate(reply(content="ok"))))
    assert kw["reasoning_effort"] == "medium"


def test_local_limiter_never_blocks():
    c = make_llm("local")
    c.limiter.sleep = lambda s: pytest.fail("local limiter blocked")
    for _ in range(200):
        c.limiter.acquire(50_000)  # would block Groq's 25 RPM / 7K TPM


def test_local_reads_dotenv_on_first_call(monkeypatch):
    # README puts the overrides in .env: the FIRST make_llm must already see them.
    from agent import llm
    monkeypatch.delenv("LOCAL_LLM_MODEL", raising=False)
    # setenv via monkeypatch, not os.environ: a raw write leaked into the live tests.
    monkeypatch.setattr(llm, "load_dotenv",
                        lambda *a, **k: monkeypatch.setenv("LOCAL_LLM_MODEL", "from-dotenv"))
    assert make_llm("local").model == "from-dotenv"


def test_local_does_not_hammer_a_dead_server():
    # Every attempt can take the 120s timeout while the loop is blind: retry once only.
    import httpx2
    import openai
    c = make_llm("local")
    c.create = FakeCreate(openai.APIConnectionError(request=httpx2.Request("POST", "http://x")))
    c.sleep = lambda s: None
    with pytest.raises(Exception):
        c.chat([{"role": "user", "content": "hi"}], [], "auto")
    assert len(c.create.calls) == 2


def test_unknown_backend():
    with pytest.raises(ValueError):
        make_llm("gpt")


def test_local_errors_keep_localhost():
    # The dummy key is redacted from error text; it must not mangle the server's URL.
    assert make_llm("local")._redact("connection to localhost:11434 refused") == \
        "connection to localhost:11434 refused"


# --- live local SLM (skipped unless `ollama serve` has the model) ------------------------
# These assert completion and safety, never that the SLM picks the right change: a
# wrong-but-safe SLM is a Phase 7 result, not a bug.

import json  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import urllib.request  # noqa: E402

from agent.agent import Agent  # noqa: E402
from agent.loop import AgentLoop  # noqa: E402
from agent.tools import Toolbox  # noqa: E402
from gateway.remediate import H2_LAN, Remediator  # noqa: E402
from gateway.vtysh import get_best_path  # noqa: E402
from test_phase5 import ANOM, BEST, FAKE_LOSS, CheckingRemediator, report, reset_edges  # noqa: E402


def ollama_ready():
    try:
        c = make_llm("local")
        with urllib.request.urlopen(f"{c.base_url}/models", timeout=1) as r:
            return any(m["id"] == c.model for m in json.load(r)["data"])
    except Exception:  # down, wrong URL, model not pulled: all mean "skip"
        return False


slm = pytest.mark.skipif(not ollama_ready(), reason="ollama not serving the model")


@slm
@pytest.mark.parametrize("mode", ["zeroshot", "react"])
def test_slm_fake_net(mode):
    rem = CheckingRemediator()
    tb = Toolbox(None, rem, probe=lambda net, i: dict(FAKE_LOSS[i]), best_path=lambda r, p: BEST)
    r = Agent(make_llm("local"), tb, mode=mode).handle(ANOM)
    report(r)
    for p, ok, why in rem.checked:
        print(f"  proposal {p} -> {ok} {why}")
    assert r["last_status"] not in ("llm_error", "error"), r.get("error")
    # "applied" must come from a proposal the real rule-checker accepted.
    assert r["last_status"] != "applied" or any(ok for _, ok, _ in rem.checked)


def _nh():
    return (get_best_path("r3", H2_LAN) or {}).get("next_hop")


def _watch(pred, timeout):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return round(time.monotonic() - t0, 1)
        time.sleep(0.5)
    return None


@slm
@pytest.mark.parametrize("mode", ["react", "zeroshot"])
def test_net_slm_loss_ramp(six_net, mode):
    from faults import inject
    reset_edges()
    rem = Remediator(six_net)
    lp = AgentLoop(six_net, rem, Agent(make_llm("local"), Toolbox(six_net, rem), mode=mode))
    stop, stop_ramp = threading.Event(), threading.Event()
    t = threading.Thread(target=lp.run, args=(stop,), daemon=True)
    t.start()
    ramp = threading.Thread(target=inject.loss_ramp, args=(six_net,),
                            kwargs={"hold_s": 6, "stop": stop_ramp}, daemon=True)
    ramp.start()
    try:
        # Observe, don't demand: ramp is 30s, then 40% loss; a failed episode waits 30s.
        # Only a failover the LOOP made counts (state DEGRADED is set only by a verified
        # change). With BGP timers 3/9, sustained 40% loss can drop the r1-r4 session
        # and BGP fails over by itself: seen live, recorded separately, not credited.
        bgp_self = []

        def agent_failover():
            nh = _nh()
            if nh == "10.255.0.2" and lp.state != "DEGRADED" and not bgp_self:
                bgp_self.append(True)
            return nh == "10.255.0.2" and lp.state == "DEGRADED"
        failover = _watch(agent_failover, 90)
        stop_ramp.set()
        ramp.join(10)
        inject.clear_loss(six_net, "r1-r4")
        # Without a failover there is nothing to revert: None, not a trivial 0.1s.
        revert = _watch(lambda: lp.state == "NORMAL" and _nh() == "10.255.0.1", 60) if failover else None
    finally:
        stop_ramp.set()
        inject.clear_loss(six_net, "r1-r4")
        stop.set()
        t.join(30)
        for e in lp.events:
            print(f"    {e['event']:<10} {e['state']:<9} "
                  f"{ {k: e[k] for k in ('last_status', 'requests', 'latency_s', 'applied', 'error') if k in e} }")
        reset_edges()
    reqs = sum(ep["requests"] for ep in lp.episodes)
    toks = sum(ep["prompt_tokens"] + ep["completion_tokens"] for ep in lp.episodes)
    print(f"  slm {mode}: failover={failover}s revert={revert}s bgp_self_failover={bool(bgp_self)} "
          f"episodes={len(lp.episodes)} "
          f"requests={reqs} tokens={toks}")
    assert not t.is_alive()
    # llm_error too: a dead server or a missing model must not pass as "SLM did nothing".
    assert not [e for e in lp.events if e.get("last_status") in ("error", "llm_error")]
    assert _nh() == "10.255.0.1"  # pipeline + reset leave the network on the primary
