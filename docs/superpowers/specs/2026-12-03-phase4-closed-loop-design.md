# Phase 4 design: non-AI closed loop (threshold baseline)

## Intent and why
A threshold-driven remediation loop that is the **non-AI baseline** for the Phase 7
comparison with the LLM agent. The rule-checker, executor, verify and rollback built
here are the SAME code the agent will use in Phase 5: the only difference between the
baseline and the agent is who produces the proposal (a threshold rule vs. the LLM).

Network intent (scope: egress h1 → h2, prefix `10.0.2.0/24`, observed at r3):
> Egress leaves via R1/ISP-A (primary). It leaves via R2/ISP-B (backup) only while the
> primary is degraded. Once the primary is healthy again, egress returns to it.

## Goals
- Detect and remediate all three Phase 3 faults:
  - loss ramp on `r1-r4`: fail over to the backup; after the fault is cleared, revert.
  - metric error (backup lp 300 in the baseline map): put egress back on the primary.
    This fault shows 0% loss, so it can only be caught by a path check.
  - link flap: end on the primary, without oscillating on every flap.
- Every change goes through `rule_check → snapshot → apply → verify → rollback`.
- Emit timestamped events (detected / proposed / rejected / applied / verified /
  rolled_back / reverted) so that Phase 7 can compute MTTR. Phase 4 keeps events
  in memory as a list of dicts; Phase 7 writes them to JSONL.

## Non-goals
- No LLM and no Groq. No multiple prefixes, no ingress traffic, no daemon or CLI service.
- No persistent logging (Phase 7).

## Anti-goals (a failure even if it "works")
- Any config change that bypasses the rule-checker.
- Oscillation: flapping primary ↔ backup on every probe or every link flap.
- A rollback that destroys config (the frr-reload 8.1 empty-target issue;
  `restore_config` already guards against it).

## Approaches considered
1. **Synchronous polling loop + explicit state machine + shared proposal pipeline.** (chosen)
   Easy to read, and state transitions map directly onto MTTR events. The proposal
   shape is exactly what the agent will emit.
2. Declarative reconciler (compute desired lp per neighbor, then diff against actual).
   Revert and misconfig fall out naturally, but there are no explicit events for MTTR,
   and it does not match the agent, which emits proposals, not desired state.
3. Event-driven monitor threads + queue. Rejected: one link and one prefix do not
   justify the threading complexity.

The user picked 1, with automatic revert, option (a).

## Design

### Proposal (shared contract with the Phase 5 agent)
`{"router": str, "prefix": str, "local_pref": int, "reason": str}`. This mirrors the
agent tool `apply_local_preference(router_id, prefix, preference_val)`. Each edge router
has exactly one eBGP WAN neighbor (`WAN_POLICY`), so the executor derives the neighbor
from the router. The proposal does not carry the neighbor.

### Single control knob (builder call, simplifies everything)
Every remediation writes the **seq 5 slot of r2's ISP-B-IN** for `10.0.2.0/24`:
- primary degraded → `lp 250` (above the primary's 200, so egress moves to the backup);
- primary healthy → `lp 100` (below 200, so egress goes to the primary). This value is
  both the **revert** action and the **metric-error fix**, because seq 5 matches before
  the faulty seq 100 (lp 300).

Revert therefore means "apply lp 100", not "delete seq 5". No separate remove
executor is needed, and every action passes through the same rule-checker. After the
first action a seq 5 entry with lp 100 stays in place permanently. It is inert, since
it equals the baseline value.

### Signals per cycle (period `T = 2s`)
- `get_link_packet_loss(net, "r1-r4")` → `loss_pct`, `link_up` (~1s, 100 probes).
- `get_best_path("r3", H2_LAN)` → `next_hop` (`10.255.0.1` = primary, `10.255.0.2` = backup).

### State machine (hysteresis)
| From | Condition | Action | To |
|---|---|---|---|
| NORMAL | `link_up == False` or `loss_pct >= LOSS_HIGH (10%)` for `N=2` consecutive cycles | propose lp 250 on r2 | DEGRADED |
| NORMAL | primary healthy (`link_up` and `loss_pct <= LOSS_LOW (2%)`) but `next_hop != primary` for `N=2` cycles | propose lp 100 on r2 (misconfig fix) | NORMAL |
| DEGRADED | primary healthy for `M=3` consecutive cycles | propose lp 100 on r2 (revert) | NORMAL |

- Loss between 2% and 10% resets both counters (dead band).
- Link down, then: BGP fast-external-failover already moves to the backup within ~0.2s, but
  the loop still enters DEGRADED. The lp 250 keeps egress on the backup while the link
  flaps, and the return to the primary happens only after `M` clean cycles. This is the
  anti-oscillation behavior for link flap.
- If the action is rejected or rolled back, the state does NOT change. The violation
  stays and is re-evaluated in the next cycle (bounded by the cooldown below).
- All thresholds are module constants (calibration knobs, as for real hardware).

### Rule-checker (`rule_check(net, proposal) -> (ok, reason)`), shared with the agent
1. `router` is an edge router present in `WAN_POLICY` (r1 or r2).
2. `prefix == "10.0.2.0/24"` (scope: h1 → h2 egress only).
3. `local_pref` is an integer in `[0, 1000]`.
4. Safety: if the proposal would move egress onto a link (the lp makes that router win),
   that link must be healthy at that moment (`get_link_packet_loss` on that router's
   WAN interface: `link_up` and `loss_pct < LOSS_HIGH`). Never fail over onto a broken
   backup.
5. Cooldown: at most 1 applied change per `COOLDOWN = 10s` (anti-oscillation, and later a
   guard against an over-eager agent).

### Executor (`execute(net, proposal) -> result`)
1. `rule_check`; on reject, return `{"status": "rejected", "reason": ...}`.
2. `snap = snapshot_config(router)`.
3. `apply_local_pref(router, neighbor, prefix, lp)` (atomic, already internally safe).
4. Verify: wait up to `VERIFY_TIMEOUT = 8s` until the best path at r3 equals the expected
   next hop (lp > 200 → the router's loopback; otherwise → primary `10.255.0.1`).
5. Verify failed → `restore_config(router, snap)` plus `clear bgp ... soft in` (CLAUDE.md
   note: without the soft-in clear, convergence takes 5–6s), then return `rolled_back`.
6. Result: `{"status": "applied"|"rejected"|"rolled_back", "reason", "t_apply", "t_verified"}`.

### Files
- `gateway/remediate.py`: proposal, `rule_check`, `execute` (shared with Phase 5).
- `baselines/threshold.py`: `ThresholdLoop` (one-cycle `step()` + `run(stop_event)`), events.
- `tests/test_phase4.py`.

### Done-criterion (tests, real root run)
- Rule-checker rejects: a non-edge router, an out-of-scope prefix, an out-of-range lp, a
  target link that is down, and a change during cooldown. Pure rule tests do not need root.
- Loss ramp → DEGRADED, egress on the backup; after `clear_loss` → revert to the primary.
- Metric error → egress back on the primary while the faulty seq 100 is still lp 300.
- Link flap (3×) → ends on the primary; at most 2 applied changes (no oscillation).
- Forced verify failure (a proposal whose expected path cannot be reached) → rollback,
  and running config is identical to the snapshot.
- All of Phase 1–3 still pass.

## Left to the builder
Exact event field names, how a forced verify failure is triggered in tests, and the
loop's fault-thread orchestration in tests.
