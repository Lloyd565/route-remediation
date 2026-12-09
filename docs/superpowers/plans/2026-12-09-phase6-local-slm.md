# Phase 6: Local SLM Baseline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run the existing Agent (zero-shot/ReAct) against a local Ollama `qwen2.5:3b` by configuration only, with live tests that skip when the server is down.

**Architecture:** Ollama serves an OpenAI-compatible API on `localhost:11434/v1`. A factory `make_llm(backend)` in `agent/llm.py` builds an `LLMClient` for `"groq"` (unchanged defaults) or `"local"`. Agent, tools, rule-checker, executor, rollback are untouched.

**Tech Stack:** Ollama (user-level, no sudo), openai SDK 3.x, pytest, Mininet/FRR (existing).

**Spec:** `docs/superpowers/specs/2026-12-09-phase6-local-slm-design.md`

## Global Constraints

- No sudo / system install: Ollama lives in `~/.local/ollama`, models in `~/.ollama`.
- Model `qwen2.5:3b` default (env `LOCAL_LLM_MODEL`); fallback `qwen2.5:1.5b` only if 3b is too slow.
- `LOCAL_URL = "http://localhost:11434/v1"` (env `LOCAL_LLM_URL`).
- Groq path unchanged: same model, `reasoning_effort="medium"`, 25 RPM / 7K TPM limiter, timeout 30s.
- `reasoning_effort` is sent only for Groq.
- SLM tests assert safety and completion, never that the SLM picks the right change.
- Pip installs (if any) with `PYTHONNOUSERSITE=1`. Commits: short conventional line, no trailer.

## Review Focus

1. Ollama not running / model not pulled → live tests SKIP (not fail); `make_llm("local")` itself must not need the server.
2. CPU inference slower than the Groq timeout → local timeout long enough (120s) that a 3B ReAct step does not surface as `APITimeoutError` retries.
3. SLM returns tool-call arguments with wrong types or a text answer instead of a tool call → episode ends `rejected`/`no_action`, never crashes (covered by existing Agent/Toolbox; the live fake-net test pins it: status is never `llm_error`/`error`).
4. `make_llm("local")` must not require `GROQ_API_KEY` (a user with only Ollama must work).
5. Unknown backend string → `ValueError`, not a silent Groq client.

---

### Task 1: Install Ollama and pull the model (environment)

**Files:**
- Modify: `README.md` (section "Local SLM (Phase 6)")

- [ ] **Step 1:** Download the Linux amd64 release from `https://ollama.com/download/` into the scratchpad, extract to `~/.local/ollama`. Check: `~/.local/ollama/bin/ollama --version` prints a version.
- [ ] **Step 2:** Start `~/.local/ollama/bin/ollama serve` (background). Check: `curl -s localhost:11434/api/version` returns JSON.
- [ ] **Step 3:** `ollama pull qwen2.5:3b`. Check: `curl -s localhost:11434/v1/models` lists `qwen2.5:3b`; `df -h ~` still > 10 GB free.
- [ ] **Step 4:** One tool-call request via the openai SDK (`base_url=LOCAL_URL`, `api_key="local"`, the agent's `APPLY_ONLY` tools, `tool_choice="required"`, `max_completion_tokens=1024`). Record: tool_calls present? latency? usage present? Expected: a tool call, usage non-null. If `max_completion_tokens` is rejected, use `max_tokens` for local in Task 2.
- [ ] **Step 5:** README section: the download/extract/serve/pull commands, and that `ollama serve` must run before Phase 6 live tests.
- [ ] **Step 6:** Commit `docs: local slm setup`.

### Task 2: `make_llm` factory

**Files:**
- Modify: `agent/llm.py`
- Create: `tests/test_phase6.py`

**Interfaces:**
- Produces: `LOCAL_URL: str`; `LOCAL_MODEL = "qwen2.5:3b"`; `LLMClient(..., timeout=30, reasoning_effort="medium")` (`None` → key omitted from the request); `make_llm(backend: str = "groq") -> LLMClient`.

- [ ] **Step 1: Failing tests** in `tests/test_phase6.py` (offline; capture kwargs with a fake `create` the same way `tests/test_phase5.py::test_chat_sends_fixed_params` does, or by inspecting the built client):

```python
def test_local_backend_config(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)  # local must not need it
    c = make_llm("local")
    assert c.model == "qwen2.5:3b" and c.base_url == LOCAL_URL

def test_local_env_overrides(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen2.5:1.5b")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://127.0.0.1:9999/v1")
    c = make_llm("local")
    assert (c.model, c.base_url) == ("qwen2.5:1.5b", "http://127.0.0.1:9999/v1")

def test_local_request_has_no_reasoning_effort():
    kw = sent_kwargs(LLMClient(create=FAKE, reasoning_effort=None))
    assert "reasoning_effort" not in kw

def test_groq_request_unchanged():
    kw = sent_kwargs(LLMClient(create=FAKE))
    assert kw["reasoning_effort"] == "medium"

def test_local_limiter_never_blocks():
    c = make_llm("local")
    for _ in range(200):
        c.limiter.acquire(50_000)  # would block Groq's 25 RPM / 7K TPM

def test_unknown_backend():
    with pytest.raises(ValueError):
        make_llm("gpt")
```
`LLMClient` stores `base_url` as an attribute for the test.

- [ ] **Step 2:** Run `.venv/bin/python -m pytest tests/test_phase6.py -v -p no:cacheprovider`. Expected: FAIL (ImportError `make_llm`).
- [ ] **Step 3:** Implement: `timeout`, `reasoning_effort` params on `LLMClient`; `make_llm("local")` = `LLMClient(model=env or LOCAL_MODEL, api_key="local", base_url=env or LOCAL_URL, limiter=RateLimiter(rpm=10**6, tpm=10**9), timeout=120, reasoning_effort=None)`; `make_llm("groq")` = `LLMClient()`. Use `max_tokens` instead if Task 1 Step 4 showed it is needed.
- [ ] **Step 4:** Run phase 5 + 6 offline: `.venv/bin/python -m pytest tests/test_phase5.py tests/test_phase6.py -q -p no:cacheprovider -k "not test_net_ and not test_live and not test_slm"`. Expected: all pass.
- [ ] **Step 5:** Commit `feat: local llm backend`.

### Task 3: Live SLM tests

**Files:**
- Modify: `tests/test_phase6.py`

**Interfaces:**
- Consumes: `make_llm("local")`; from `tests/test_phase5.py`: `CheckingRemediator`, `FAKE_LOSS`, `BEST`, `ANOM`, `report`, `reset_edges` (import them; do not copy).

- [ ] **Step 1:** `slm = pytest.mark.skipif(not ollama_ready(), reason=...)` where `ollama_ready()` GETs `{LOCAL_URL}/models` (timeout 1s) and checks the model id is listed; any exception → False.
- [ ] **Step 2:** `test_slm_fake_net[zeroshot|react]`: same setup as `test_live_fake_net` with `make_llm("local")`. Assert `r["last_status"] not in ("llm_error", "error")`, and `r["last_status"] != "applied" or any(ok for _, ok, _ in rem.checked)` (an "applied" outcome must come from a proposal the real rule-checker accepted). Print `report(r)` and proposals.
- [ ] **Step 3:** `test_net_slm_loss_ramp[react|zeroshot]`: as `test_net_live_agent_loss_ramp` but with `make_llm("local")`, and without asserting failover/revert. Run the ramp (`hold_s=6`), then clear, give the loop 60s, stop it. Assert: the loop thread ended, no event has `last_status == "error"`, and after `reset_edges()` r3's next hop is `10.255.0.1`. Print events and `episodes/requests/tokens`, plus whether failover and revert happened (data for Phase 7).
- [ ] **Step 4:** Run with Ollama up: `.venv/bin/python -m pytest tests/test_phase6.py -k slm_fake -v -s -p no:cacheprovider` then `sudo -n .venv/bin/python -m pytest tests/test_phase6.py -k net_slm -v -s -p no:cacheprovider`. Expected: PASS, outcomes printed. With Ollama stopped: SKIPPED.
- [ ] **Step 5:** Full suite as root: `sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider`. Expected: 0 failed, 0 skipped (Ollama up, `.env` present).
- [ ] **Step 6:** CLAUDE.md: Phase 6 `[x]` with test count and measured SLM latency/outcomes; gotchas found. Commit `test: local slm live tests` and `docs: phase 6 results`.
