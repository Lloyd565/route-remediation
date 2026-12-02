# Phase 5 design: LLM agent (zero-shot and ReAct) on Groq

## Intent and why
Replace *who proposes* in the Phase 4 closed loop with an LLM, keeping everything else
identical, so that Phase 7 can compare threshold vs. zero-shot vs. ReAct on decision
quality, latency, request/token cost, and safety rejections. Detection stays the
Phase 4 threshold logic (user choice (a)): the LLM is called only when the loop has
detected a violation, never on every cycle (free tier: 1K RPD).

## Goals
- `LLMClient`: a model-agnostic, OpenAI-compatible client for Groq
  (`openai/gpt-oss-20b` from `LLM_MODEL`). It has a 2-D rate limiter (≤25 RPM and
  ≤7000 TPM, sliding 60s windows). On 429 it honors `retry-after`, then falls back to
  exponential backoff + jitter. It records token usage per call.
- Three agent tools, with summarized output: `query_bgp_routes(router_id)`,
  `get_link_packet_loss(interface_id)`, `apply_local_preference(router_id, prefix,
  preference_val)`. The last one goes through `Remediator.execute` (rule-check, verify,
  rollback). There is no other path to config.
- Two modes:
  - **zero-shot**: 1 request. The prompt carries the context, only
    `apply_local_preference` is offered, and `tool_choice="required"`.
  - **ReAct**: all 3 tools, ≤ `MAX_STEPS = 5` LLM requests per episode.
    `apply_local_preference` returning `applied` ends the episode. `rejected` /
    `rolled_back` / `error` go back to the model, which may retry within the step budget.
- `AgentLoop`: the Phase 4 detection, where the action comes from the agent.
- Everything is testable without root, network or API key (scripted fake LLM, fake
  tools). Live Groq tests are skipped when `GROQ_API_KEY` is absent.

## Non-goals
- No local SLM (Phase 6), no JSONL writing and no experiment runner (Phase 7).
- No prompt tuning or few-shot examples beyond what is needed to pass the tests.
- No framework (LangChain etc.), no new dependency (`openai` 3.41 and `python-dotenv`
  are already in requirements).

## Anti-goals
- The API key in any committed file, log, event or transcript.
- An LLM output that reaches FRR without `Remediator.rule_check`.
- Quota burn: re-calling the LLM every 2s cycle while a violation persists.
- Hidden cost: requests or tokens that are not accounted in the episode result.

## Approaches considered
1. **Hand-rolled tool-calling loop on the `openai` SDK.** (chosen by the user) No new
   dependencies, full control of the rate limit, every token measurable, easy to mock.
2. LangChain/LangGraph ReAct agent. Rejected: heavy dependency, and token accounting
   and retry are hidden, which works against the 2-D limiter and Phase 7 metrics.
3. JSON mode, no tool calling. Rejected: CLAUDE.md fixes tool calling with 3 tools.

## Design

### `agent/llm.py`
- `RateLimiter(rpm=25, tpm=7000, clock=time.monotonic, sleep=time.sleep)`:
  - `acquire(est_tokens)` blocks until one more request AND `est_tokens` fit in the
    last 60s, then reserves them.
  - `settle(est_tokens, actual_tokens)` replaces the reservation with the actual usage.
  - An estimate larger than the whole TPM budget is admitted alone, once the window is
    empty, instead of blocking forever.
- Token estimate: `len(json.dumps(messages) + json.dumps(tools)) // 4 + max_tokens`. It is
  conservative: Groq counts completion tokens against TPM, and gpt-oss reasoning tokens
  are part of the completion.
- `LLMClient(model=env LLM_MODEL, api_key=env GROQ_API_KEY,
  base_url="https://api.groq.com/openai/v1", limiter, max_retries=5, create=None)`:
  - `chat(messages, tools, tool_choice) -> (message, usage_dict)`.
  - `reasoning_effort="low"` (fewer tokens and less latency for a 1-decision task),
    `max_completion_tokens=1024`, `temperature=0`.
  - 429: sleep `retry-after` seconds if the header is present, else
    `min(30, 2**attempt) + uniform(0, 1)`. 5xx, connection errors and timeouts use the
    same backoff. After `max_retries` it raises `LLMError`.
  - `create` is injectable, so tests never touch the network.
- `.env` is loaded with `python-dotenv` in `LLMClient`. The key is never included in
  exceptions, events or transcripts.

### `agent/tools.py`
- `TOOLS`: OpenAI tool JSON schemas with short descriptions.
- `Toolbox(net, remediator, probe=get_link_packet_loss, best_path=get_best_path)`, with
  `call(name, args_json) -> dict`. It never raises; any failure comes back as
  `{"error": "..."}` for the model to read.
  - `query_bgp_routes(router_id)`: the best path for `10.0.2.0/24` on that router,
    `{router, prefix, next_hop, local_pref, as_path}` (or `{"error": "no route"}`).
    `router_id` must be one of r1..r6.
  - `get_link_packet_loss(interface_id)`:
    `{interface, link_up, loss_pct, rtt_avg_ms, qdisc_dropped}` (drops `peer`).
    `interface_id` must be an existing router interface.
  - `apply_local_preference(router_id, prefix, preference_val)`: maps to the proposal
    `{"router", "prefix", "local_pref", "reason": "agent"}`, calls
    `remediator.execute`, and returns `{status, reason}`. No type coercion: a
    `"250"` goes to the rule-checker as is and gets rejected there (Phase 4 contract).
  - Unknown tool, bad JSON, or missing/extra arguments → `{"error": ...}`.

### `agent/agent.py`
- `Agent(llm, toolbox, mode="react"|"zeroshot", max_steps=5)`, with
  `handle(anomaly: dict) -> dict`.
  - `anomaly = {"kind": "degraded"|"recovered"|"misconfig", "signals": {...}, "state": str}`.
  - Result: `{mode, applied: dict|None, last_status, steps, requests,
    prompt_tokens, completion_tokens, latency_s, transcript}`.
  - `applied` is the proposal that was verified. `last_status` is the last
    `apply_local_preference` status, or `"no_action"`, or `"llm_error"`.
- System prompt (shared by both modes), written in English and kept short:
  - the network intent;
  - topology facts: edges r1 (ISP-A, primary, baseline lp 200) and r2 (ISP-B, backup,
    baseline lp 100); r3 is core; the prefix is `10.0.2.0/24`; higher lp wins; WAN
    interfaces `r1-r4` and `r2-r5`;
  - the rule constraints (edge routers only, that prefix, integer lp 0..1000, cooldown,
    target link must be healthy);
  - the instruction to act with one `apply_local_preference` call.

  It does NOT state the baseline's chosen values (250/100): choosing them is the
  agent's job.
- zero-shot user message: the anomaly plus `query_bgp_routes("r3")`, gathered by
  the code, not by the model.
- ReAct user message: the anomaly only. The model gathers what it wants.
- An `LLMError` ends the episode with `last_status="llm_error"`, with no exception to
  the loop.
- Transcript: the message list with tool results; the key is never in it.

### `agent/loop.py`
- `AgentLoop(ThresholdLoop)` with `__init__(net, remediator, agent, ...)`.
- It overrides a new `ThresholdLoop.act(p, s) -> list[(proposal, result)]` hook
  (refactor: Phase 4's `step` calls `self.act`, whose default is the current single
  `remediator.execute(p)`).
- `AgentLoop.act` calls `agent.handle({"kind": p["reason"], "signals": s, "state":
  self.state})` and logs an `agent` event with the episode metrics (no transcript in
  the event; it is kept in `self.episodes`).
- State after an applied change becomes `"DEGRADED" if expected_exit(proposal) == "r2"
  else "NORMAL"`, for both loops. It is equivalent for the baseline, and correct for an
  agent whose `reason` label says nothing.
- Anti-quota-burn: after an episode with no applied change, `AgentLoop` will not call
  the agent again for `AGENT_RETRY_S = 30` s. The counters keep running, so the next
  trigger comes once the time is up.

### Tests (`tests/test_phase5.py`)
Non-root, offline:
- **RateLimiter** (fake clock/sleep):
  - the 26th request in 60s waits;
  - a token-heavy request waits for the TPM window;
  - `settle` frees the over-reservation;
  - an oversized estimate does not deadlock.
- **LLMClient retry** (fake `create`):
  - a 429 with `retry-after: 3` sleeps 3;
  - a 429 without the header backs off and sleeps ≤ 31;
  - giving up after `max_retries` raises `LLMError`;
  - the key does not appear in the `LLMError` message.
- **Toolbox**:
  - the summary fields only;
  - bad router/interface → error dict;
  - bad JSON → error dict;
  - `"250"` reaches the rule-checker and comes back `rejected`.
- **Agent** with a scripted fake LLM:
  - zero-shot: 1 request yields an applied proposal;
  - ReAct: query → loss → apply yields applied in 3 requests;
  - ReAct: rejected → retry → applied;
  - ReAct: max_steps is honored (`no_action`);
  - a text-only reply means `no_action`;
  - `LLMError` means `llm_error`;
  - token totals are summed from usage.
- **AgentLoop** with a fake agent:
  - state follows `expected_exit`;
  - no re-call within `AGENT_RETRY_S`;
  - the Phase 4 loop tests still pass after the `act` refactor.

Live Groq (skipped without `GROQ_API_KEY`, no root):
- A zero-shot and a ReAct episode against a **fake network** (canned tool results
  showing 20% loss on `r1-r4`). The model's apply must be a well-formed call that
  the rule-checker accepts. Print tokens, requests and latency.

Root + live Groq (skipped without `GROQ_API_KEY`):
- loss ramp → failover → revert with `AgentLoop` in **ReAct** mode, and the same in
  **zero-shot** mode. The fault orchestration is the same as Phase 4. Assert that the
  run ends on the primary and that requests per run ≤ 15.

Done-criterion: all of the above pass (live ones with the user's key in `.env`), and
the Phase 1–4 suite stays green.

## Left to the builder
The exact prompt wording within the facts above, the tool description strings, the
scripted fake LLM's shape, and the event field names (consistent with Phase 4).
