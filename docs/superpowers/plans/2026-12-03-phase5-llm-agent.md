# Phase 5 LLM Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An LLM agent (zero-shot and ReAct) on Groq that replaces the Phase 4 threshold proposal, with a 2-D rate-limited client, 3 summarized tools, and a loop that keeps Phase 4 detection.

**Architecture:** `agent/llm.py` (RateLimiter + LLMClient, the only network code) → `agent/tools.py` (Toolbox: 3 tools, never raises, apply goes through `Remediator.execute`) → `agent/agent.py` (Agent.handle: one episode) → `agent/loop.py` (AgentLoop overrides `ThresholdLoop.act`).

**Tech Stack:** Python 3.10, `openai` 3.41 (OpenAI-compatible Groq endpoint), `python-dotenv`, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-03-phase5-llm-agent-design.md`

## Global Constraints
- Model: `LLM_MODEL` env (default `openai/gpt-oss-20b`); base_url `https://api.groq.com/openai/v1`; key `GROQ_API_KEY` from `.env`.
- Limiter: `rpm=25`, `tpm=7000`, sliding 60s windows. Request params: `reasoning_effort="low"`, `temperature=0`, `max_completion_tokens=1024`.
- Retry: 429 → `retry-after` header seconds if present, else `min(30, 2**attempt) + random.uniform(0, 1)`. The same backoff applies to 5xx, `APIConnectionError` and `APITimeoutError`. Other 4xx → raise `LLMError` at once. `max_retries=5`.
- The API key never appears in exceptions, events or transcripts.
- `MAX_STEPS=5` (ReAct), `AGENT_RETRY_S=30`.
- Offline tests: `.venv/bin/python -m pytest tests/test_phase5.py -v -k "not net and not live" -p no:cacheprovider`. Full suite: `sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider`.
- Commits: one short conventional line, NO trailer. Code and comments in English; comments say *why*.

## Review Focus
1. The model emits several tool calls in one message (parallel calls, e.g. two applies). Every call must get a tool result message, or the next request is invalid. After an `applied`, the remaining calls get `{"error": "episode finished"}` (Task 3 test).
2. Groq 400 (e.g. `tool_use_failed` on a malformed generated call) must not be retried as if transient. It raises `LLMError` → `llm_error` (Task 1 test).
3. `GROQ_API_KEY` is missing → `LLMClient()` raises `LLMError("GROQ_API_KEY not set")` at construction, not an opaque SDK error mid-incident (Task 1 test).
4. The assistant message is sent back to Groq. gpt-oss responses carry extra fields (`reasoning`), so only `role/content/tool_calls` are re-sent: `LLMClient` normalizes them (Task 1 test).
5. A tool arg `interface_id` naming a host or nonexistent interface (`"h1-r3"`, `"r1-r9"`) gets an error dict, not a KeyError (Task 2 test).

---

### Task 1: Rate-limited LLM client

**Files:**
- Create: `agent/__init__.py` (empty), `agent/llm.py`
- Test: `tests/test_phase5.py`

**Interfaces:**
- Produces:
  - `class LLMError(RuntimeError)`
  - `class RateLimiter(rpm=25, tpm=7000, clock=time.monotonic, sleep=time.sleep)` with `acquire(est_tokens: int) -> None` and `settle(est_tokens: int, actual_tokens: int) -> None`.
  - `estimate_tokens(messages: list, tools: list, max_tokens: int) -> int` = `len(json.dumps(messages) + json.dumps(tools)) // 4 + max_tokens`.
  - `class LLMClient(model=None, api_key=None, base_url=GROQ_URL, limiter=None, max_retries=5, create=None, sleep=time.sleep)` with `chat(messages: list, tools: list, tool_choice: str = "auto") -> tuple[dict, dict]`:
    - the message dict is `{"role": "assistant", "content": str|None, "tool_calls": [{"id", "type": "function", "function": {"name", "arguments"}}]}`, with `tool_calls` omitted when there are none;
    - the usage dict is `{"prompt_tokens", "completion_tokens", "total_tokens"}`.
  - `create` defaults to `openai.OpenAI(api_key, base_url).chat.completions.create`; when `create` is given, no key is needed.

- [ ] **Step 1: Write failing tests:**
  - `test_limiter_rpm`: with a fake clock, 25 `acquire(10)` calls don't sleep; the 26th sleeps until the oldest is >60s old.
  - `test_limiter_tpm`: `acquire(6000)` then `acquire(2000)` → it sleeps (6000+2000 > 7000).
  - `test_limiter_settle_frees`: `acquire(6000)`, `settle(6000, 1000)`, `acquire(5000)` → no sleep.
  - `test_limiter_oversized_no_deadlock`: `acquire(9000)` on an empty window returns.
  - `test_chat_normalizes_message`: the fake `create` returns a SimpleNamespace with `reasoning`, `content=None` and one tool call. The returned dict has exactly the keys `role, content, tool_calls`, and usage is a dict.
  - `test_retry_after_honored`: `create` raises `openai.RateLimitError` built from `httpx.Response(429, headers={"retry-after": "3"}, request=httpx.Request("POST", "http://x"))`, then succeeds. Recorded sleeps contain 3.0.
  - `test_backoff_without_header`: the same without the header → one sleep in [1, 31].
  - `test_gives_up`: it always raises 429 → `LLMError` after 5 retries; `"sk-secret"` (the client's api_key) is not in `str(err)`.
  - `test_400_not_retried`: an `openai.BadRequestError` (400) → `LLMError`, `create` called once.
  - `test_missing_key`: `monkeypatch.delenv("GROQ_API_KEY")` plus a dotenv load that cannot find it → `LLMClient()` raises `LLMError("GROQ_API_KEY not set")`.
- [ ] **Step 2: Run the offline tests.** Expected: FAIL (ImportError).
- [ ] **Step 3: Implement `agent/llm.py`.** Limiter: two deques of `(t, n)`. Load `.env` with `dotenv.load_dotenv()` only when `create is None`.
- [ ] **Step 4: Run the offline tests.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: rate-limited groq client`

### Task 2: Agent tools

**Files:**
- Create: `agent/tools.py`
- Test: `tests/test_phase5.py` (append)

**Interfaces:**
- Consumes: `gateway.remediate.{H2_LAN, Remediator}`, `gateway.vtysh.get_best_path`, `telemetry.probe.get_link_packet_loss`.
- Produces:
  - `TOOLS: list[dict]` (OpenAI function schemas for the 3 tools, `additionalProperties: false`);
  - `APPLY_ONLY: list[dict]` (just the apply schema);
  - `ROUTERS = ("r1", … "r6")`;
  - `class Toolbox(net, remediator, probe=get_link_packet_loss, best_path=get_best_path)` with `call(name: str, args_json: str) -> dict`, which never raises.
  - Interface validity: the name matches `^r[1-6]-r[1-6]$` and exists on the node (`interface_id in net[router].intfNames()`). With `net=None` (tests) only the regex is checked.

- [ ] **Step 1: Write failing tests** (a fake probe/best_path and a fake remediator that records proposals and returns a configurable status):
  - `test_tool_query_summary`: returns exactly `{router, prefix, next_hop, local_pref, as_path}`;
  - `test_tool_query_bad_router`: `"r9"` → a dict with `"error"`;
  - `test_tool_query_no_route`: best_path None → `{"error": "no route"}`;
  - `test_tool_loss_summary`: the keys are `{interface, link_up, loss_pct, rtt_avg_ms, qdisc_dropped}`, and `peer` is dropped;
  - `test_tool_loss_bad_interface`: parametrized over `"h1-r3"` and `"r1-r9;reboot"` → error;
  - `test_tool_apply_maps_proposal`: the recorded proposal is `{"router": "r2", "prefix": H2_LAN, "local_pref": 250, "reason": "agent"}`; returns `{status, reason}`;
  - `test_tool_apply_string_not_coerced`: `preference_val "250"` passes through unchanged, so the real `Remediator(None, probe=ok)` returns `rejected`;
  - `test_tool_bad_json_and_unknown`: `"{"` and the name `"rm_rf"` → error dicts;
  - `test_tool_extra_arg`: `{"router_id": "r3", "x": 1}` → error.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement `agent/tools.py`.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: agent tools`

### Task 3: Agent episode (zero-shot and ReAct)

**Files:**
- Create: `agent/agent.py`
- Test: `tests/test_phase5.py` (append)

**Interfaces:**
- Consumes: `LLMClient.chat` shape, `LLMError` (Task 1); `Toolbox.call`, `TOOLS`, `APPLY_ONLY` (Task 2).
- Produces:
  - `SYSTEM_PROMPT: str` (facts per the spec; does not contain "250");
  - `class Agent(llm, toolbox, mode="react", max_steps=5)` with `handle(anomaly: dict) -> dict`. The result keys are `mode, applied, last_status, steps, requests, prompt_tokens, completion_tokens, latency_s, transcript`.
  - Zero-shot: the user message = anomaly JSON + `toolbox.call("query_bgp_routes", '{"router_id": "r3"}')`; `tools=APPLY_ONLY`, `tool_choice="required"`; 1 request.
  - ReAct: `tools=TOOLS`, `tool_choice="auto"`; the loop runs ≤ `max_steps` requests. A message without tool calls ends the episode (`no_action` unless something was already applied).

- [ ] **Step 1: Write failing tests** with `ScriptedLLM(replies: list[dict])` (it returns the replies in order with usage `{10, 5, 15}` and records the messages and `tool_choice` it received) and a fake Toolbox:
  - `test_zeroshot_one_request`: requests==1, `tool_choice=="required"`, the tools are only the apply schema, and `applied` equals the proposal.
  - `test_react_query_loss_apply`: 3 scripted calls → `applied`, steps 3, tokens 30/15.
  - `test_react_retry_after_reject`: apply → `rejected`, then apply → `applied`. The model saw the `rejected` tool message.
  - `test_react_max_steps`: it always queries → `last_status == "no_action"`, requests == 5.
  - `test_text_reply_no_action`.
  - `test_llm_error`: the LLM raises `LLMError` → `last_status == "llm_error"`, no exception.
  - `test_parallel_calls_all_answered`: one message with 2 applies, the first applied → the transcript has 2 tool messages with matching `tool_call_id`, and the second is `{"error": "episode finished"}`.
  - `test_prompt_does_not_leak_baseline`: `"250" not in SYSTEM_PROMPT`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement `agent/agent.py`.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat: zero-shot and react agent`

### Task 4: Agent loop (+ the Phase 4 `act` refactor)

**Files:**
- Modify: `baselines/threshold.py` (`step` calls `self.act(p, s)`; state from `expected_exit`)
- Create: `agent/loop.py`
- Test: `tests/test_phase5.py` (append); `tests/test_phase4.py` must stay green unchanged.

**Interfaces:**
- Consumes: `ThresholdLoop` (Phase 4), `gateway.remediate.expected_exit`, `Agent.handle` (Task 3).
- Produces:
  - `ThresholdLoop.act(p: dict, s: dict) -> list[tuple[dict, dict]]` (default: `[(p, remediator.execute(p))]`, wrapped as now);
  - `class AgentLoop(ThresholdLoop)` with `__init__(net, remediator, agent, observe=None, period_s=PERIOD_S)` and `episodes: list[dict]`.
  - `AGENT_RETRY_S = 30` in `agent/loop.py`.

- [ ] **Step 1: Write failing tests** with a `FakeAgent` that returns a configurable result:
  - `test_agentloop_state_from_exit`: the agent applies r2 lp 400 (the reason label is irrelevant) → `DEGRADED`; then r2 lp 50 → `NORMAL`.
  - `test_agentloop_no_recall_within_retry`: with a fake clock, an episode with `applied=None` → the next trigger within 30s does not call the agent; after 31s it does.
  - `test_agentloop_logs_agent_event`: the event `agent` has `mode, requests, prompt_tokens, completion_tokens, latency_s, last_status` and no `transcript`; `episodes[-1]` has the transcript.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Refactor `ThresholdLoop.step` → `act` and implement `AgentLoop`.** Inject the clock: `AgentLoop(..., clock=time.monotonic)`.
- [ ] **Step 4: Run the Phase 4 and Phase 5 offline tests.** `.venv/bin/python -m pytest tests/test_phase4.py tests/test_phase5.py -k "not net and not live" -p no:cacheprovider` → PASS.
- [ ] **Step 5: Commit** `feat: agent loop on phase 4 detection`

### Task 5: Live Groq tests + docs

**Files:**
- Test: `tests/test_phase5.py` (append)
- Modify: `CLAUDE.md`

- [ ] **Step 1: Write the live tests** (`pytest.mark.skipif` when there is no `GROQ_API_KEY` after `load_dotenv()`):
  - `test_live_zeroshot_fake_net` and `test_live_react_fake_net`: a real `LLMClient` and a Toolbox over a fake net (r1-r4 loss 20%, r2-r5 healthy, best path primary) with a real `Remediator(None, probe=fake)` whose `execute` is replaced by a recorder returning `applied`. Assert that a recorded proposal passed `rule_check`, and print the tokens, requests and latency.
  - `test_net_live_agent_loss_ramp[react|zeroshot]` (root + key): as Phase 4's loss-ramp test, with `AgentLoop`. It ends on the primary in NORMAL, and the sum of requests ≤ 15. Reuse `running_loop`-style helpers: import `reset_remediation`, `nh` from `test_phase4`.
- [ ] **Step 2: Run the offline suite + whole root suite.** Without a key the live tests are SKIPPED: report that honestly, and do not claim live success.
- [ ] **Step 3: If `.env` holds a key, run the live tests**: `sudo -n .venv/bin/python -m pytest tests/test_phase5.py -v -s -k live -p no:cacheprovider` → PASS. Record the tokens, latency and requests.
- [ ] **Step 4: Update `CLAUDE.md`** (Phase 5 [x] only if the live tests ran; else [~] with what is pending) and commit `test: phase 5 live tests` + `docs: phase 5 notes`.
