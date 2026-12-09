# Phase 7: Experiment Runner Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `sudo -n .venv/bin/python experiments/run.py` runs a resumable sweep of 6 methods × 3 faults × N runs on the 6-router network and appends one honest JSON line per run.

**Architecture:** Pure logic (outcome attribution, resume/ordering, parsers) lives in small offline-tested modules under `experiments/`; `experiments/run.py` is the thin root-only orchestrator (topology per cell, reset per run, collectors, fault schedule, loop). Hooks in existing code: LLM call telemetry + daily-quota fast-fail, applied-event fields, netem delay, bfdd.

**Tech Stack:** Python 3.10 stdlib (argparse, json, threading), Mininet, FRR 8.1 (bgpd, bfdd), iperf3, existing agent/baseline modules.

**Spec:** `docs/superpowers/specs/2026-12-09-phase7-experiment-runner-design.md`

## Global Constraints

- Methods: `static`, `threshold`, `groq-zeroshot`, `groq-react`, `slm-zeroshot`, `slm-react`. Faults: `gradual`, `metric`, `flap`. Default `--runs 10`.
- `run_id = f"{fault}:{method}:{i}"`. A run is complete iff a line with that id has `"status": "ok"`.
- Schedules (relative to `t_fault`, after 10 s warm-up): gradual = delay 50 ms + loss 5/10/20/40 %, 10 s per step, hold 40 % to +90 s, clear at +90, end +150, `t_violation` = start of 10 % step; metric = error at 0, clear +60, end +90, `t_violation` = 0; flap = `link_flap(count=3, down_s=3, up_s=10)`, end +80, `t_violation` = first link down.
- PRI = `10.255.0.1` (r1), BAK = `10.255.0.2` (r2). Settle hold = 5.0 s. Path poll 0.5 s, CPU sample 1 s.
- `retry-after` capped at 60 s; 429 whose message contains "per day" → `LLMError("daily quota: ...")`, no retry.
- Output default `experiments/out/campaign.jsonl` (gitignored); transcripts `experiments/out/transcripts.jsonl`.
- Existing behaviour of Phases 1–6 unchanged (new params default to old behaviour); full suite stays green.
- Root runs only via `sudo -n .venv/bin/python ...`. Commits: short conventional line, no trailer.

## Review Focus

1. A loop "verifies" a change onto an exit the protocol already moved traffic to (flap fast-failover) → credited `protocol`, not `loop` (Task 3 test `test_flap_protocol_first_not_credited_to_loop`).
2. Metric fault that never takes effect (path never leaves PRI) → outcome `fault_effective: false`, not a fake instant success (Task 3 test `test_metric_never_effective`).
3. Runner killed mid-run / rerun → no duplicate complete lines, partial runs retried (Task 4 test `test_resume_ignores_non_ok`).
4. Ollama down while `slm-*` requested → those cells skipped with a message, others run (Task 6 Step 4 dry-run check).
5. Groq daily quota mid-campaign → run marked `quota`, later groq runs skipped this invocation, non-Groq continue (Task 4 test `test_quota_stops_groq_only`).

---

### Task 1: LLM telemetry, daily-quota fast-fail, retry-after cap

**Files:** Modify `agent/llm.py`; Test `tests/test_phase7.py` (create).

**Interfaces:**
- Produces: `LLMClient.calls: list[dict]` — one per HTTP attempt `{"t": float, "latency_s": float, "status": "ok"|"429"|"error", "prompt_tokens": int|None, "completion_tokens": int|None}`; `LLMError` message prefix `"daily quota: "`; `RETRY_AFTER_CAP_S = 60.0`.

- [ ] **Step 1: Failing tests** (reuse `FakeCreate`, `reply`, `status_err`, `client` from `test_phase5`):
```python
def test_calls_recorded_per_attempt():  # one 429 then ok -> 2 entries, statuses ["429","ok"], ok has tokens 100/20
def test_daily_quota_no_retry():
    # RateLimitError whose message has "tokens per day (TPD)": raises LLMError starting "daily quota",
    # create called exactly once
def test_retry_after_capped():  # retry-after: 3600 -> the one sleep is 60.0
def test_per_minute_429_still_retries():  # message "tokens per minute (TPM)" then ok -> succeeds
```
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_phase7.py -v -p no:cacheprovider` → FAIL (no `calls`, retries daily quota).
- [ ] **Step 3:** Implement in `LLMClient.chat`: append to `self.calls` in every branch; check `"per day" in str(e).lower()` in the RateLimitError branch before retrying; `delay = min(delay, RETRY_AFTER_CAP_S)`.
- [ ] **Step 4:** Run phase 5/6/7 offline: `.venv/bin/python -m pytest tests/test_phase5.py tests/test_phase6.py tests/test_phase7.py -q -p no:cacheprovider -k "not test_net_ and not test_live and not test_slm"` → all pass.
- [ ] **Step 5:** Commit `feat: llm call telemetry and daily quota stop`.

### Task 2: Hooks in loop, faults, topology (applied fields, netem delay, bfdd)

**Files:** Modify `baselines/threshold.py`, `faults/inject.py`, `topo/six_router.py`; Test `tests/test_phase7.py`.

**Interfaces:**
- Produces: `applied` events carry `proposal` (dict) and `exit` (`"r1"|"r2"|None`); `inject.set_loss(net, intf, pct, delay_ms=0)`; `inject.loss_ramp(..., delay_ms=0)`; `inject.bfd(net, on: bool)` toggles `neighbor <peer> bfd` on both ends of r1–r4 and r2–r5; bfdd runs on r1, r2, r4, r5.

- [ ] **Step 1: Failing tests:**
```python
def test_applied_event_has_proposal_and_exit():  # ThresholdLoop + FakeRemediator returning exit "r2"
    # -> applied event has proposal == the proposal and exit == "r2"
def test_set_loss_delay_command(monkeypatch):  # capture netexec cmd
    # delay_ms=50, pct=5 -> "tc qdisc replace dev r1-r4 root netem delay 50ms loss 5%"
    # delay_ms=0 -> exactly the old command (no "delay")
```
- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** Implement; bfdd added to `confs` for r1, r2, r4, r5 (after bgpd is fine). `bfd(net, on)` uses `vtysh(router, "configure terminal", "router bgp", f"[no ]neighbor {peer} bfd", "end")` with peers from `link_ends`.
- [ ] **Step 4:** Offline suite as Task 1 Step 4 + test_phase4 offline → pass. Root check: `sudo -n .venv/bin/python -m pytest tests/test_phase2.py tests/test_phase7.py -v -s -p no:cacheprovider` with a new root test `test_net_bfd_peers_up(six_net)`: `bfd(six_net, True)`; within 15 s `vtysh("r1","show bfd peers json")` lists peer `10.2.14.4` with `status == "up"`; then `bfd(six_net, False)` and the peer is gone (within 15 s). Expected PASS. If bfdd cannot run in the namespaces: ledger a Ruling (spec fallback: BGP-only static), mark the test skipped with that reason.
- [ ] **Step 5:** Commit `feat: experiment hooks in loop, faults and topology`.

### Task 3: Outcome attribution (pure)

**Files:** Create `experiments/__init__.py`, `experiments/outcome.py`; Test `tests/test_phase7.py`.

**Interfaces:**
- Produces: `nh_at(path, t) -> str|None` (path = sorted `[{"t","nh"}]`, value of last entry with t ≤ t); `settle(path, nh, since, end, hold=5.0) -> float|None` (earliest t0 ≥ since at which path is `nh` and stays `nh` until min(t0+hold, end)); `outcome(rec: dict) -> dict` where `rec` has `method, fault, t_violation, t_clear, t_end, path, events, marks` (`marks` = `[{"t","what"}]`, flap uses `"down"`/`"up"`), returning
  `{"failover": {"t","s","by"}|None, "revert": {...}|None, "fix": {...}|None, "mttr_s", "success": bool, "protocol_rescue": bool, "fault_effective": bool, "path_changes": int, "applied", "rejected", "rolled_back"}`.
- Attribution: candidate = first `applied` event with `exit` == target router and `t_apply` ≤ settle time + 1.0; credited `"loop"` (time = its `t_verified`) iff `nh_at(path, t_apply) != target nh`; else `"protocol"` (time = settle time). Static method: always `"protocol"`.
- Success per spec section "Outcome"; `mttr_s` = gradual `failover.s`, metric `fix.s`, flap `failover.s`.

- [ ] **Step 1: Failing tests** (hand-built records, times in seconds from 0):
```python
def test_settle_requires_hold():  # PRI@0, BAK@10, PRI@12, BAK@20 (to end 40) -> settle(BAK,0,40)==20
def test_gradual_loop_failover_and_revert():  # t_violation 10, t_clear 80; applied exit r2 t_apply 21 t_verified 22,
    # path BAK@22; applied exit r1 t_apply 85 t_verified 86, PRI@86 -> failover by loop s=12, revert by loop,
    # success True, mttr_s 12
def test_gradual_protocol_rescue_not_success():  # path BAK@60 with no applied event -> by protocol,
    # loop method: success False, protocol_rescue True
def test_static_gradual_protocol_success():  # method static, same path -> success True
def test_flap_protocol_first_not_credited_to_loop():  # down@0, BAK@0.2; applied exit r2 t_apply 4 -> by protocol;
    # final PRI -> success True (riding it out is fine), mttr_s 0.2
def test_flap_pinned_on_backup_fails():  # final path BAK at t_end -> success False
def test_flap_change_onto_dead_link_fails():  # down@0..3; applied exit r1 t_apply 1.5 -> success False
    # (flap success also requires: no applied with exit r1 while r1-r4 is between a "down" and the next "up" mark)
def test_metric_fix_by_loop():  # t_violation 0; BAK@1; applied exit r1 t_apply 8 t_verified 9; PRI@9 -> fix by loop s=9, success
def test_metric_never_effective():  # path stays PRI throughout -> fault_effective False, success False, fix None
def test_metric_static_fails():  # static, BAK@1 to end -> success False
```
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_phase7.py -v -k "settle or gradual or flap or metric" -p no:cacheprovider` → FAIL (module missing).
- [ ] **Step 3:** Implement `experiments/outcome.py`. Metric: `fix` is the first PRI settle after the path first left PRI (after `t_violation`, before `t_clear`); never left → `fault_effective False`.
- [ ] **Step 4:** same command → PASS.
- [ ] **Step 5:** Commit `feat: experiment outcome attribution`.

### Task 4: Campaign store, resume, ordering, quota rule (pure)

**Files:** Create `experiments/campaign.py`; Test `tests/test_phase7.py`.

**Interfaces:**
- Produces: `METHODS`, `FAULTS` (tuples in spec order); `completed(path) -> set[str]` (ids with status ok; missing file → empty; skips blank/corrupt lines); `pending(faults, methods, runs, done) -> list[tuple[fault, method, i]]` ordered by fault, then method with non-`groq-*` first (keeping spec order within groups), then i; `append(path, rec)` (one line, flush + fsync, creates parent dir); `is_daily_quota(episodes) -> bool` (any `error` starting `"daily quota"`); `next_runs(pending_list, groq_blocked: bool)` filters groq methods when blocked.

- [ ] **Step 1: Failing tests:**
```python
def test_resume_ignores_non_ok(tmp_path):  # lines ok/error/quota/corrupt -> completed == {ok id}
def test_pending_order_groq_last():  # faults (gradual,), all methods, runs 2 -> static,threshold,slm-*,groq-* order, i inner
def test_pending_skips_done():
def test_quota_stops_groq_only():  # is_daily_quota([{"error":"daily quota: TPD"}]) True; next_runs(..., True) has no groq-*
def test_append_roundtrip(tmp_path):
```
- [ ] **Step 2:** run → FAIL. **Step 3:** implement. **Step 4:** run → PASS.
- [ ] **Step 5:** Commit `feat: resumable campaign store`.

### Task 5: Collectors (path watcher, CPU, iperf3)

**Files:** Create `experiments/collect.py`; Test `tests/test_phase7.py`.

**Interfaces:**
- Produces: `cpu_pct(prev: tuple, cur: tuple) -> float` from two `/proc/stat` "cpu" tuples (busy = total − idle − iowait); `parse_iperf(json_text, t0) -> list[{"t","bps"}]` (t = t0 + interval `end`; empty list on invalid/partial JSON); `Sampler(fn, period_s)` thread with `.start()`, `.stop() -> list[{"t", **fn()}]` used for path (`fn` returns `{"nh": ...}`, transitions only kept via `transitions(samples)`) and CPU; `transitions(samples) -> list[{"t","nh"}]` (first sample + every change).

- [ ] **Step 1: Failing tests:** `test_cpu_pct` (idle delta 50 of total 100 → 50.0), `test_parse_iperf` (two intervals fixture → 2 points, bps from `sum.bits_per_second`), `test_parse_iperf_partial` (truncated → []), `test_transitions` (A,A,B,B,A → 3 entries).
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5:** Commit `feat: experiment collectors`.

### Task 6: Runner CLI and per-run protocol

**Files:** Create `experiments/run.py`; Modify `README.md` (how to run a campaign); Test: dry-run + live pilot.

**Interfaces:**
- Consumes: Tasks 1–5; `six_router.start/stop`, `Remediator`, `ThresholdLoop`, `AgentLoop`, `Agent`, `Toolbox`, `make_llm`, `inject.*`, `get_best_path`.
- Produces: CLI `--methods`, `--faults`, `--runs`, `--out`, `--dry-run`; JSONL lines `{"type":"meta",...}` per invocation and `{"type":"run",...}` per run as in the spec.

- [ ] **Step 1:** Implement: per cell boot topology, start `iperf3 -s` on h2; per run: reset (clear netem, link up, `clear_metric_error`, clear seq 5 on r1/r2 + soft in, `bfd(net, False)`, wait ≤15 s PRI, else `status:"error"`), start iperf client (`-J -i 1 -t <warm-up + end>`), CPU + path samplers, method (static → `bfd(net, True)`), warm-up 10 s, fault schedule with `marks`, collect, `outcome()`, append; drain `llm.calls`, write transcripts sidecar. Groq quota → stop groq runs. `slm-*` requested but Ollama not ready → skip with message. Meta line: git commit, models, LOSS thresholds, BGP timers, BFD on/off support, sysctls, Ollama version, smoke latency (one Groq `chat` with `APPLY_ONLY` tools, only if a groq method is selected).
- [ ] **Step 2:** `.venv/bin/python experiments/run.py --dry-run --runs 2` → prints 36 pending ids, groq last per fault; with Ollama down, slm cells reported skipped.
- [ ] **Step 3:** Pilot (root): `sudo -n .venv/bin/python experiments/run.py --runs 1 --methods threshold static --faults gradual metric flap --out experiments/out/pilot.jsonl` → 6 `ok` lines; threshold gradual/metric `success: true` by loop; static flap `success: true`; inspect one line by hand (path, cpu, iperf non-empty).
- [ ] **Step 4:** Start Ollama; pilot the AI methods: `--runs 1 --methods groq-zeroshot groq-react slm-zeroshot slm-react` → 12 more lines, rerun same command → "0 pending".
- [ ] **Step 5:** README section; commit `feat: experiment runner`.

### Task 7: Phase close

- [ ] **Step 1:** Full test suite as root (`sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider`) → 0 failed, 0 skipped (Ollama up, `.env` present).
- [ ] **Step 2:** CLAUDE.md: Phase 7 `[x]` with test count, pilot findings, campaign command; commit `docs: phase 7 results`.
- [ ] **Step 3:** Hand the full campaign command to the user (`--runs 10`, ~7 h, 2 days for Groq quota); it is data collection, not part of the done-criterion.
