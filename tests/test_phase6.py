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


def test_unknown_backend():
    with pytest.raises(ValueError):
        make_llm("gpt")


def test_local_errors_keep_localhost():
    # The dummy key is redacted from error text; it must not mangle the server's URL.
    assert make_llm("local")._redact("connection to localhost:11434 refused") == \
        "connection to localhost:11434 refused"
