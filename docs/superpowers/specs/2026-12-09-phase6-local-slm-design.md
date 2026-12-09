# Phase 6: Local SLM baseline (design, short)

## Intent
A third decision-maker for the Phase 7 comparison: a small language model running on
this laptop, no cloud. Same Agent (zero-shot/ReAct), same tools, same rule-checker,
executor and rollback as the Groq agent, so Phase 7 measures only *who decides*:
threshold vs. cloud LLM vs. local SLM (MTTR, success, rejected proposals, tokens).

## Goals / non-goals / anti-goals
- Goal: `Agent` runs against a local OpenAI-compatible server by configuration only.
- Goal: live acceptance tests (fake net + real network) that skip when the server is down.
- Non-goal: making the SLM *good*. A wrong-but-safe SLM is a result, not a bug: tests
  assert the episode completes and the pipeline stays safe, not that the SLM succeeds.
- Non-goal: GPU (no NVIDIA driver installed), prompt changes per backend, fine-tuning.
- Anti-goal: anything that changes the Groq path's behaviour or the shared pipeline.

## Constraints (measured 2026-12-09)
- CPU only (16 vCPU), ~7 GiB RAM available, 18 GB free disk: 1.5–3B quantized models.
- No system install without asking: runtime goes in the user's home, no sudo.
- Root tests (`sudo -n .venv/bin/python`) run in the host netns, so they reach
  `localhost:11434` like the user does.

## Approaches
- **A. Ollama, user-level (picked).** Release tarball extracted under `~/.local/ollama`,
  `ollama serve` started by hand; native tool calling for Qwen2.5, OpenAI API at `/v1`.
- B. llama-cpp-python server in the venv: no extra binary, but tool calling goes through
  an emulated chat format that is unreliable for small models.
- (Dropped) transformers on CPU: torch is GBs, slow, no OpenAI server.
User picked A with the recommended model.

## Design
- Model `qwen2.5:3b` (~1.9 GB); `qwen2.5:1.5b` is the fallback if 3b is too slow.
- `agent/llm.py`: one factory `make_llm(backend)` with backends `"groq"` (today's
  defaults, unchanged) and `"local"`: `base_url=LOCAL_URL` (`http://localhost:11434/v1`,
  env `LOCAL_LLM_URL`), model env `LOCAL_LLM_MODEL` (default `qwen2.5:3b`), dummy API
  key, a limiter that never blocks (no quota locally), and a longer timeout (CPU).
  `LLMClient` gains only a `timeout` parameter.
- Request parameters: `reasoning_effort` is a gpt-oss knob; it is sent only for Groq.
  Whether Ollama honours `max_completion_tokens` is verified live, else `max_tokens`.
- Tests (`tests/test_phase6.py`): offline factory tests; `test_slm_fake_net[mode]`
  (like `test_live_fake_net`, asserts no `llm_error` and that anything applied passed the
  rule-checker, prints the outcome); `test_net_slm_loss_ramp[mode]` on the real network,
  asserts the loop survives and the network ends back on the primary after the fault
  clears (the test's own cleanup guarantees the latter). Both skip if the server is down.
- Docs: how to install/start Ollama (commands) in README.

## Left to the builder
Exact Ollama release/tarball, how to detect "server up" for skipif, CPU latency numbers.
