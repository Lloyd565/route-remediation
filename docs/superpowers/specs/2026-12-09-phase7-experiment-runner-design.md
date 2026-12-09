# Phase 7: Experiment runner + JSONL logs (design)

## Intent and why
Produce the data the T06 assignment asks for (slides in `docs/Screenshot from 2026-12-09
16-20-*.png`, 16-21-10): a parameter sweep of **3 faults × zero-shot vs ReAct × 10 runs**
on Groq, compared against **static BFD/BGP failover**, a **static Python script** (our
threshold loop) and a **local SLM**, measuring remediation latency, tokens per incident,
API cost ($0, free tier), host CPU offload, MTTR and remediation success. Phase 8 turns
the JSONL into tables and figures; Phase 7 only has to make the data complete, honest
and resumable.

## Goals
- One CLI, `experiments/run.py`, that runs any subset of the sweep and appends one JSON
  line per run to a campaign file. Re-running skips completed runs (resumable across the
  2 days the Groq quota needs).
- Six methods: `static`, `threshold`, `groq-zeroshot`, `groq-react`, `slm-zeroshot`,
  `slm-react`. Three faults: `gradual`, `metric`, `flap`. Default 10 runs per cell (180).
- Continuous iperf3 TCP h1→h2 during every run (assignment step "Fault injection").
- Per run: path timeline at r3, loop events, per-request LLM telemetry (latency, tokens,
  steps), host CPU samples, iperf3 per-second throughput, and a computed outcome.

## Non-goals
- Tables, plots, statistics (Phase 8).
- Changing detection thresholds, the rule-checker or the agent prompt.
- Committing raw data: `experiments/out/` stays gitignored (already is).

## Anti-goals (failure even if it "works")
- Crediting a method with a failover BGP/BFD did by itself (seen in Phase 6): MTTR for
  loop methods comes from the loop's own verified change, never from the path alone.
- Runs contaminating each other (leftover seq 5, netem, BFD config, metric error).
- A quota-exhausted Groq run recorded as a method failure.

## Constraints
- Groq free tier: 200K tokens/day. ~300K tokens for the 60 Groq runs → 2 days. The
  runner must stop asking Groq once the daily quota is gone and leave those runs pending.
- Runs as root via the existing NOPASSWD rule: `sudo -n .venv/bin/python experiments/run.py ...`.
- Ollama must be serving for `slm-*` (runner refuses those methods otherwise, with a message).
- Host is the emulator: SLM inference competes with Mininet for CPU (this is the point of
  the CPU metric; nothing to "fix").

## Approaches (user picked A)
- **A. One CLI, fresh topology per cell (method × fault), reset between runs.** 18 boots
  (~13s each), resumable, cells isolated from each other. **Picked.**
- B. One process per run: cleanest isolation, +13s × 180 runs for no measured benefit
  (the reset is already proven by the Phase 4–6 tests).
- C. pytest-parametrized experiments: not resumable, output mixed with test output.

## Decisions taken with the user
- Gradual failure = netem **delay 50 ms from the start**, loss stepping **5 → 10 → 20 →
  40 %** (the slide's ">50 ms, 5 %" is the first step). Detection (loss ≥ 10 %) unchanged.
- Static BFD/BGP baseline = **no loop**; BFD enabled on the eBGP sessions (r1↔r4, r2↔r5,
  both ends) **only during static runs**. Fallback if bfdd does not work in the Mininet
  namespaces: BGP timers 3/9 only, recorded in the campaign metadata.
- 10 runs per cell for every method.

## Design

### Fault schedules (fixed, identical for every method)
All times relative to `t_fault`; each run starts with 10 s warm-up (traffic on, loop on,
no fault) so the loop and iperf3 reach steady state.
- `gradual`: `netem delay 50ms loss {5,10,20,40}%`, 10 s per step, then hold 40 % until
  +90 s; clear at +90 s; observe until +150 s. `t_violation` = start of the 10 % step.
- `metric`: `metric_error` (r2 baseline lp 300) at 0; clear at +60 s; observe until +90 s.
  `t_violation` = 0.
- `flap`: `link_flap(count=3, down_s=3, up_s=10)` (link always ends up, ~39 s); observe
  until +80 s. `t_violation` = first link down.
`inject.set_loss` gains an optional `delay_ms` (default 0, so Phase 3–6 behaviour stays).

### Per-run protocol
1. Reset: clear netem on r1-r4, link r1-r4 up, `clear_metric_error`, remove seq 5 on r1
   and r2 (`reset_edges`), remove BFD config, wait ≤ 15 s for the primary path at r3.
   Reset failure → run recorded `status: "error"` (retried next invocation).
2. Start iperf3 client h1→h2 (`-J -i 1 -t <run length>`; server on h2 per cell).
3. Start CPU sampler (host-wide `/proc/stat`, 1 s) and path watcher (r3 best path every
   0.5 s, record transitions `{t, next_hop}`).
4. Start the method: loop thread (threshold / AgentLoop with `make_llm("groq"|"local")`
   and mode), or for `static` apply BFD config and start nothing.
5. Warm-up 10 s, `t_fault = now`, run the fault schedule, observe to the end.
6. Stop everything, collect, compute outcome, append one line, flush.

### Outcome (computed by the runner, raw data kept for Phase 8 to recompute)
Builder-check answers, all **my calls** (marked so the user can check them):
- **Attribution (my call).** A path move is credited to the loop only if r3's path was
  NOT already on that exit at the applied event's `t_apply` (the change actually moved
  traffic). Otherwise it is credited to the protocol (`by: "protocol"`), even if the loop
  later logs a verified change to the same exit. "Reached" means reached and held ≥ 5 s
  (path watcher), so an oscillating static/BFD path does not count until it settles.
- **Two phases, measured separately (my call).** Each run records
  `failover: {t, s (from t_violation), by}` and `revert: {t, s (from t_clear), by}`
  (`null` if it never happened), plus `path_changes` (count of r3 transitions: oscillation).
- **Headline `mttr_s` (my call)** = time to restore the intent from `t_violation`:
  `gradual` → `failover.s`; `metric` → time to egress back on r1 while the error is
  present; `flap` → time until egress is on a live link (r2 while r1-r4 is down; usually
  the protocol's ~0.2 s fast-external-failover).
- **Success (my call)**, within the observation window:
  - `gradual`: failover by the method under test (`loop` for loop methods, `protocol` for
    static) AND final egress on r1. A loop rescued by the protocol is not a success
    (`protocol_rescue: true`).
  - `metric`: egress back on r1 by the method while the error is present (static cannot
    do this: an expected failure that shows the baseline's limit).
  - `flap`: final egress on r1 AND no applied change while r1-r4 was down that left
    egress on it, AND no applied change still in place that pins egress to r2 after the
    flap ends. Doing nothing and letting the protocol ride it out is a success.
- Counters: applied, rejected, rolled_back, episodes, requests, prompt/completion tokens,
  llm_errors; `quota_exhausted`.
- `ThresholdLoop._log` for `applied` events gains `proposal` and `exit` (needed above).

### LLM telemetry
`LLMClient` records one entry per HTTP attempt in a list the runner drains per run:
`{t, latency_s, status ("ok"|"429"|"error"), prompt_tokens, completion_tokens}`.
Agent steps per episode already exist (`steps`). Transcripts go to a sidecar
`transcripts.jsonl` (`run_id`, episode index, messages) for qualitative analysis.

### Quota handling (my call on the mechanism)
- Daily vs per-minute 429: Groq's 429 body names the limit (e.g. "tokens per day (TPD)",
  "requests per day (RPD)"). `LLMClient` raises at once, without retrying, on a 429 whose
  message mentions "per day", as `LLMError("daily quota: ...")`. Per-minute 429s keep the
  existing retry path.
- `retry-after` is capped at 60 s, so a long header can never sleep a loop thread past
  its run.
- A run with a "daily quota" `llm_error` is `status: "quota"` (not complete) and stops all
  further `groq-*` runs in this invocation; other methods continue; the next day's
  invocation resumes them. A per-minute 429 that still fails after retries is a normal
  `llm_error` in a completed run.

### Files and CLI
- `experiments/run.py`: CLI `--methods`, `--faults`, `--runs` (default 10), `--out`
  (default `experiments/out/campaign.jsonl`), `--dry-run` (print the pending run list).
  Order: for each fault, for each method (non-Groq first), runs 0..N-1.
- `experiments/` modules as needed (fault schedules, collectors, outcome); pure parts
  (outcome computation, resume logic, JSONL I/O) unit-tested offline.
- Campaign metadata line (`"type": "meta"`, once per invocation): git commit, models,
  thresholds, BGP/BFD timers, sysctls, Ollama version, start time, and a smoke test: one
  Groq zero-shot request latency (assignment setup step 5, "under 800 ms").
- `topo/six_router.py` starts `bfdd` on r1, r2, r4, r5 (idle until configured).

### JSONL run line (fields; values illustrative)
`{"type":"run","run_id":"gradual:groq-react:3","status":"ok"|"error"|"quota",
"method","fault","i","t_start","t_fault","t_violation","t_clear","path":[{t,nh}],
"events":[...],"episodes":[{requests,steps,latency_s,prompt_tokens,completion_tokens,
last_status}],"llm_calls":[...],"cpu":[{t,pct}],"iperf":[{t,bps}],"outcome":{...},
"error":null}`

## Left to the builder
Module split inside `experiments/`, exact BFD commands/timers (FRR 8.1 defaults are
fine), iperf3 port/flags, how to detect a dead Ollama up front (reuse `ollama_ready`
logic), the exact holding rule for `protocol` resolution beyond "≥ 5 s".
