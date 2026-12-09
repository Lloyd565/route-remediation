# Phase 4 Closed Loop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A threshold-driven closed loop (non-AI baseline) that detects the three Phase 3 faults and remediates them via a shared rule-check → apply → verify → rollback pipeline.

**Architecture:** `gateway/remediate.py` holds the pipeline the Phase 5 agent will reuse (`Remediator.rule_check/execute`). `baselines/threshold.py` is a synchronous polling loop with a 2-state machine (NORMAL/DEGRADED) that turns signals into proposals. Every action writes seq 5 of r2's ISP-B-IN: lp 250 = fail over, lp 100 = revert or misconfig fix.

**Tech Stack:** Python 3.10, Mininet 2.3, FRR 8.1 (vtysh), pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-03-phase4-closed-loop-design.md`

## Global Constraints
- Prefix in scope: `10.0.2.0/24` only. Primary exit r1 (loopback `10.255.0.1`, lp 200), backup r2 (`10.255.0.2`, baseline lp 100).
- Constants (module-level, calibration knobs): `LOSS_HIGH=10.0`, `LOSS_LOW=2.0`, `N_DEGRADE=2`, `N_MISCONFIG=3`, `M_RECOVER=3`, `PERIOD_S=2.0`, `COOLDOWN_S=10.0`, `VERIFY_TIMEOUT_S=8.0`, `LP_FAILOVER=250`, `LP_NORMAL=100`, lp range `[0, 1000]`.
- `N_MISCONFIG=3` (not 2, as the spec says). Reason: after a link-up BGP needs ~2s to return to the primary. 2 cycles (~4s) would misread that window as a misconfig and add an extra change on every flap. This is a builder deviation, justified by the anti-oscillation anti-goal.
- Every config change goes through `Remediator.execute`. Nothing calls `apply_local_pref` directly from the loop.
- Root tests: `sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider`. Non-root unit tests: `.venv/bin/python -m pytest tests/test_phase4.py -v -k "not net"`.
- Commit messages: one short conventional line, NO trailer.
- Code identifiers and comments in English. Comments explain *why*.

## Review Focus
1. Probe raises (`RuntimeError` from unexpected fping output) → the loop must not die; log a `probe_error` event and skip the cycle (Task 2 test).
2. `get_best_path` returns `None` during convergence → `next_hop=None`, no crash; it counts as "not primary" (Task 2 test).
3. `execute` hits a `VtyshError` from apply → return `{"status": "error"}`, no state transition, the loop keeps running (Task 2 test via a fake remediator).
4. Proposal `local_pref` is a str/float/bool (the LLM will send JSON) → rejected by rule 3, no coercion (Task 1 test).
5. `stop` set mid-run → `run()` returns within one period (Task 2 test).

---

### Task 1: Shared remediation pipeline

**Files:**
- Create: `gateway/remediate.py`
- Test: `tests/test_phase4.py`

**Interfaces:**
- Consumes: `gateway.vtysh.{apply_local_pref, snapshot_config, restore_config, get_best_path, vtysh}`, `telemetry.probe.{get_link_packet_loss, link_ends}`, `topo.six_router.WAN_POLICY`.
- Produces:
  - Constants above (`LOSS_HIGH`, `LOSS_LOW`, `COOLDOWN_S`, `VERIFY_TIMEOUT_S`, `H2_LAN`, `PRIMARY_NH="10.255.0.1"`).
  - `wan_intf(router: str) -> str`: `"r1"→"r1-r4"`, `"r2"→"r2-r5"`, derived from `WAN_POLICY`.
  - `expected_exit(proposal: dict) -> str`: the edge router ("r1"/"r2") that wins after the change. Rule: the proposal's router with its new lp vs. the other edge at its baseline lp (`WAN_POLICY`); a tie goes to r1. Add a `# ponytail:` comment: it assumes the other edge is at baseline, and it should read the actual lp if the agent ever touches both.
  - `class Remediator(net, probe=get_link_packet_loss, clock=time.monotonic, verify_timeout=VERIFY_TIMEOUT_S)`:
    - `rule_check(p: dict) -> tuple[bool, str]`: the 5 spec rules, in order. Reason strings: `"router not an edge router"`, `"prefix out of scope"`, `"local_pref must be int in [0, 1000]"`, `"target link unhealthy: <intf>"`, `"cooldown"`.
    - `execute(p: dict) -> dict` returning `{"status": "applied"|"rejected"|"rolled_back"|"error", "reason": str, "t_apply": float|None, "t_verified": float|None}`.

- [ ] **Step 1: Write failing non-root rule tests** (fake `probe`, fake `clock`, `net=None`):

```python
def ok_probe(net, intf): return {"link_up": True, "loss_pct": 0.0}
def down_probe(net, intf): return {"link_up": False, "loss_pct": 100.0}
P = {"router": "r2", "prefix": "10.0.2.0/24", "local_pref": 250, "reason": "t"}

def test_rule_accepts_valid():      assert Remediator(None, probe=ok_probe).rule_check(P) == (True, "ok")
def test_rule_non_edge():           assert not Remediator(None, probe=ok_probe).rule_check({**P, "router": "r3"})[0]
def test_rule_prefix_scope():       assert not Remediator(None, probe=ok_probe).rule_check({**P, "prefix": "10.0.1.0/24"})[0]
@pytest.mark.parametrize("lp", [-1, 1001, "250", 250.0, True])
def test_rule_lp_range_and_type(lp): assert not Remediator(None, probe=ok_probe).rule_check({**P, "local_pref": lp})[0]
def test_rule_target_link_down():   assert Remediator(None, probe=down_probe).rule_check(P) == (False, "target link unhealthy: r2-r5")
def test_rule_cooldown():  # after an applied change at t=0, a change at t=5 is refused, at t=11 allowed
    ...  # set r._last_applied = 0.0; clock returns 5.0 then 11.0
def test_expected_exit():
    assert expected_exit(P) == "r2"
    assert expected_exit({**P, "local_pref": 100}) == "r1"
    assert expected_exit({**P, "local_pref": 200}) == "r1"  # tie -> primary
```

The safety rule probes the link of `expected_exit(p)`, so a revert (lp 100) checks `r1-r4`.

- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_phase4.py -v -k "not net"`. Expected: FAIL (ImportError).
- [ ] **Step 3: Implement `rule_check`, `wan_intf`, `expected_exit`.** Rule 3 uses `type(lp) is int` (it rejects bool and float without coercion).
- [ ] **Step 4: Write the root tests** (prefix `test_net_`, using the `six_net` fixture):
  - `test_net_execute_failover_and_back`: execute r2 lp 250 → `status=="applied"`, `get_best_path("r3", H2_LAN)["next_hop"]=="10.255.0.2"`; a new `Remediator` (fresh cooldown) executes r2 lp 100 → applied, next_hop `10.255.0.1`.
  - `test_net_forced_rollback`: `monkeypatch.setattr(remediate, "expected_exit", lambda p: "r2")`, then execute r2 lp **150** (the path stays primary, so verify must fail) → `status=="rolled_back"`, `snapshot_config("r2")` equals the snapshot taken before the call, next_hop `10.255.0.1`.
- [ ] **Step 5: Implement `execute`:** rule_check → `snapshot_config` → `apply_local_pref(router, link_ends(net, wan_intf(router))[1], prefix, lp)` → `wait` (poll 0.2s, up to `verify_timeout`) for next_hop == loopback of `expected_exit(p)` → on failure `restore_config` plus `vtysh(router, f"clear bgp ipv4 unicast {nbr} soft in")`. Catch `VtyshError` → `"error"`. Set `_last_applied` only on `"applied"`.
- [ ] **Step 6: Run** `sudo -n .venv/bin/python -m pytest tests/test_phase4.py -v -s -p no:cacheprovider`. Expected: all PASS.
- [ ] **Step 7: Commit** `git commit -m "feat: rule-checker and remediation pipeline"`

### Task 2: Threshold loop

**Files:**
- Create: `baselines/__init__.py` (empty), `baselines/threshold.py`
- Test: `tests/test_phase4.py` (append)

**Interfaces:**
- Consumes: `Remediator.execute`, `get_link_packet_loss`, `get_best_path`, constants from Task 1.
- Produces: `class ThresholdLoop(net, remediator, observe=None, period_s=PERIOD_S)` with:
  - `state: str` (`"NORMAL"`/`"DEGRADED"`), `events: list[dict]` (each `{"t": time.time(), "event": str, ...}`; event names: `detected`, `proposed`, `rejected`, `applied`, `rolled_back`, `error`, `probe_error`).
  - `observe() -> dict` `{"loss_pct": float, "link_up": bool, "next_hop": str|None}` (default: a real probe of `r1-r4` plus the best path at r3; injectable for tests).
  - `decide(sig: dict) -> dict | None`: pure apart from the counters; returns a proposal (`router "r2"`, `prefix H2_LAN`, lp `LP_FAILOVER` or `LP_NORMAL`, reason `"degraded"`/`"recovered"`/`"misconfig"`) per the spec's state table. Loss in (2, 10) resets all counters.
  - `step() -> None`: observe (exception → `probe_error` event, return) → decide → `remediator.execute` → log the result → on `"applied"` move state (`"degraded"`→DEGRADED, `"recovered"`→NORMAL) and reset the counters.
  - `run(stop: threading.Event) -> None`: `step()` then `stop.wait(max(0, period_s - elapsed))`.

- [ ] **Step 1: Write failing non-root tests** using a `FakeRemediator` (records proposals, returns a configurable status) and signal dicts:
  - `test_decide_degrade_needs_n`: 1× `{loss 20, up, nh primary}` → None; 2nd → proposal lp 250 reason "degraded".
  - `test_decide_link_down_degrades`: 2× `link_up False` → lp 250.
  - `test_decide_deadband_resets`: loss 20, 5, 20 → None every time.
  - `test_decide_recover_needs_m`: in DEGRADED, 2× healthy → None, 3rd → lp 100 "recovered".
  - `test_decide_misconfig`: NORMAL, healthy, nh `10.255.0.2` → None ×2, 3rd → lp 100 "misconfig"; `next_hop None` behaves the same.
  - `test_step_no_transition_unless_applied`: with FakeRemediator returning "rolled_back" then "error", state stays NORMAL after the degrade proposal.
  - `test_step_probe_error`: `observe` raises RuntimeError → `events[-1]["event"]=="probe_error"`, no exception.
  - `test_run_stops`: `stop.set()` from a Timer after 0.1s with `period_s=2` → `run` returns in < 2.5s.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_phase4.py -v -k "not net"`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement `ThresholdLoop`** in `baselines/threshold.py`.
- [ ] **Step 4: Run** the same command. Expected: all non-net tests PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: threshold closed loop"`

### Task 3: End-to-end fault tests + docs

**Files:**
- Test: `tests/test_phase4.py` (append)
- Modify: `CLAUDE.md` (roadmap Phase 4 [x], with notes)

**Interfaces:**
- Consumes: `ThresholdLoop`, `Remediator`, `faults.inject.{loss_ramp, clear_loss, metric_error, clear_metric_error, link_flap}`, `tests.conftest.wait_for`.

Each test: a new `Remediator(six_net)` plus `ThresholdLoop`, `loop.run` in a daemon thread, and a `finally` that stops the loop and clears the fault. The test asserts on `get_best_path("r3", H2_LAN)["next_hop"]` and on `loop.events`.

- [ ] **Step 1: Write the tests:**
  - `test_net_loss_ramp_failover_and_revert`: `loss_ramp(hold_s=6)` in a thread → `wait_for` state DEGRADED and nh `10.255.0.2` (timeout 60) → `clear_loss` → `wait_for` state NORMAL and nh `10.255.0.1` (timeout 60). Print the detect → applied timing.
  - `test_net_metric_error_fixed`: `metric_error(six_net)` → `wait_for` nh `10.255.0.1` and an `applied` event with reason "misconfig" (timeout 40); assert `"set local-preference 300"` is still in `vtysh("r2", "show running-config")`.
  - `test_net_link_flap_no_oscillation`: `link_flap(count=3)` (blocking, ~39s) → then `wait_for` nh `10.255.0.1` and state NORMAL (timeout 60); assert `sum(e["event"]=="applied" for e in loop.events) <= 2`.
- [ ] **Step 2: Run the whole suite as real root** `sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider`. Expected: everything PASSES, Phase 1–3 included. If something fails: find the root cause first and explain it to the user before trying a fix.
- [ ] **Step 3: Update `CLAUDE.md`:** mark Phase 4 [x] with the test count and date; notes on `N_MISCONFIG=3` (the reason), the seq 5 lp 100 left in place (inert), and the measured detect→verified timings.
- [ ] **Step 4: Commit** `git commit -m "test: phase 4 end-to-end faults"` then `git commit -m "docs: phase 4 notes"`
