# CLAUDE.md: Closed-Loop Route Remediation (T06)

Course project (Otomasi Jaringan & SDN). An agent loop on the Linux host monitors
a Mininet network of FRRouting routers. When an intent is violated (e.g. the
primary link degrades), the anomaly goes to a cloud LLM (Groq), which proposes a
local-preference change via tool calling. A proposal is applied **only after
passing a local rule-checker**, atomically via vtysh, then verified; on failed
verification the config is rolled back.

## Working agreement (from the user)
- Explain to the user in **Bahasa Indonesia**; code identifiers/comments in English.
- Validate small before scaling. Every phase has a done-criterion proven by a real
  command/test run. Show real output, never claim success without evidence.
- Comments explain *why*, not just *what*.
- On failure: explain the root cause before trying another fix.
- Ask before installing system packages or running sudo commands that change the
  system. Stop at the end of each phase and wait for the user.
- Design decisions below are final: do not change them without asking.

## Final design decisions
- **LLM:** `openai/gpt-oss-20b` on Groq (Llama-3.1-8B deprecated by Groq 2026-08-16).
  Client must be model-agnostic: Groq is OpenAI-compatible, model = config string.
- **Free-tier limits gpt-oss-20b:** 30 RPM, 1K RPD, 8K TPM, 200K TPD. Rate limiter is
  two-dimensional (requests AND tokens per minute), safety margin ~25 RPM / ~7K TPM.
  On HTTP 429 honor `retry-after`, then exponential backoff + jitter as fallback.
- **Remediation scope:** egress traffic h1 → h2 only. Local-pref only affects AS exit
  selection.
- **Target topology (Phase 2):**
  - AS65001: R3 (core, to h1), R1 (edge A), R2 (edge B). OSPF + iBGP full mesh.
  - R1 ↔ R4 (ISP-A, AS65002) primary, local-pref 200.
  - R2 ↔ R5 (ISP-B, AS65003) backup, local-pref 100.
  - R4 and R5 both connect to R6 (AS65004), which connects to h2.
- **Telemetry:** tc-netem loss is NOT visible in interface error counters
  (`ip -s link`). Detect via active probing (fping/ping per link) and
  `tc -s qdisc` (dropped field).
- **Agent tools (3):** `query_bgp_routes(router_id)`, `get_link_packet_loss(interface_id)`,
  `apply_local_preference(router_id, prefix, preference_val)`. Tool output is
  summarized: parse vtysh JSON, send only relevant fields (token budget).
- **Non-AI baseline first:** a threshold script using the SAME rule-checker,
  executor and rollback as the agent.
- **Secrets:** `GROQ_API_KEY` in `.env` (gitignored). Never write the key to a
  committed file or to logs.

## Environment facts (verified 2026-10-29)
- Ubuntu 22.04.5 bare metal, kernel 6.8, 16 vCPU, 15 GiB RAM. Mininet 2.3.0,
  FRR 8.1 (Ubuntu pkg), Python 3.10.12, sch_netem, iperf3, fping present.
- The host's own `frr` systemd service is active. `vtysh` without `-N` reaches IT,
  not a Mininet router.
- sudo needs a password, but a NOPASSWD rule (/etc/sudoers.d/route-remediation)
  allows `sudo -n /usr/bin/mn` and `sudo -n .venv/bin/python ...`. Run tests with:
  `sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider`.
- Venv uses `--system-site-packages` (mininet from apt). Always pip install with
  `PYTHONNOUSERSITE=1`: otherwise pip treats packages in ~/.local as satisfied,
  and root (which doesn't see ~/.local) fails with ModuleNotFoundError.

## Implementation notes / gotchas (Phase 1–3)
- One FRR instance per router via `-N <name>` (pathspace): sockets/pids in
  `/var/run/frr/<name>/`, config in `/tmp/frr/<name>/` (`gateway.vtysh.CONF_DIR`).
  vtysh must always use `--config_dir /tmp/frr -N <name>`. Daemons are started with
  node.cmd (inside the netns); vtysh works from the host (unix sockets are fs objects).
- Daemons must run as user `frr` (default). `-u root` fails: "root is not part of vty group".
- `vtysh.conf` per router must set `hostname <name>`, else the host's hostname
  leaks into `show running-config`.
- FRR 8.1 eBGP: `no bgp ebgp-requires-policy` needed, else routes are dropped.
- `show bgp ipv4 unicast <p> json`: `locPrf` is ABSENT when no LOCAL_PREF attr →
  effective value = default 100. Summary JSON has `as`/`peers` at top level.
- **frr-reload 8.1 danger:** if the target file fails `vtysh -m -f` parsing, it
  proceeds with an EMPTY target and deletes the whole running config.
  `restore_config` validates first; snapshots strip the "Building configuration" banner.
- `router bgp` without ASN enters the default instance (used by apply_local_pref).
- Shared FRR start/stop lives in `topo/frr.py`; topologies only describe nodes/configs.
- 6-router addressing (`topo/six_router.py`): link a-b on S.0/24 → rN = S.N, host = S.10;
  loopback rN = 10.255.0.N; interface names `<self>-<peer>` (e.g. `r1-r4`).
  h1 gw 10.0.1.3 (r3), h2 gw 10.0.2.6 (r6). `--print-config` dumps configs without root.
- OSPF on veth: `ip ospf network point-to-point` (avoids ~40s DR wait). Full topology
  converges in ~13s.
- `apply_local_pref` contract: it INSERTS `permit 5` into the neighbor's existing inbound
  route-map (baseline ISP-A-IN/ISP-B-IN use seq 100), or creates `RR-LP-IN-<nbr>`
  (+ catch-all permit 1000) if there is none. Baseline maps must not use seq ≤ 5.
- FRR 8.1: neighbor JSON is `show bgp neighbors <ip> json`
  (`show bgp ipv4 unicast neighbors ...` does not exist); route-map name at
  `[ip].addressFamilyInfo.ipv4Unicast.routeMapForIncomingAdvertisements`.
- Rollback latency: apply converges in <1s (explicit `clear ... soft in`), but
  `restore_config` relies on FRR's route-map timer (~5–6s back to primary). Relevant
  for Phase 4 MTTR; add a soft-in clear after restore if it matters.
- Isolation leak: ospfd writes `/var/run/frr/ospfd-gr.json` (path ignores `-N`), shared
  by all ospfd instances. Harmless while OSPF graceful-restart is NOT configured.
- Run commands inside a router with `telemetry.probe.netexec(node, cmd)` (mnexec -a pid,
  one process per call), NOT `node.cmd()`: node.cmd shares one shell per node and is not
  thread-safe; faults run in threads concurrently with probes.
- Telemetry verified: netem 20% on r1-r4 → fping loss ~20%, qdisc `dropped` > 0, while
  /sys/.../statistics tx_errors/tx_dropped stay 0 (design premise confirmed).
- Faults (`faults/inject.py`): netem on local egress of `r1-r4`; metric_error edits the
  BASELINE seq 100 of ISP-B-IN (not seq 5, which is the remediation slot); link_flap
  always ends with the link up. Metric error shows 0% link loss: loss-based detection
  alone cannot catch it (needs a path/intent check).
- Link flap: failover to backup ~0.2s after down (fast-external-failover), primary
  back ~2s after link up (no connect-retry tuning needed).
- Phase 4 loop has ONE knob: seq 5 of r2's ISP-B-IN for 10.0.2.0/24. lp 250 = failover,
  lp 100 = revert AND metric-error fix (seq 5 matches before the faulty seq 100). Revert never
  deletes seq 5, so an lp 100 entry stays (inert). It also masks a later metric error:
  experiments must reset r2 to baseline per run (`reset_remediation` in tests/test_phase4.py).
- `N_MISCONFIG=3` (not 2): after link-up BGP takes ~2s back to primary; 2 cycles would
  read that as a misconfig on every flap. Measured detect→verified: loss ramp 2.2s
  (triggers at ~19% loss), metric error 2.2s; flap = 2 applied changes total, the rule
  "target link unhealthy" correctly blocked a revert mid-flap. Apply→verified ~1.1s.
- Proposals are refused (not coerced) unless `local_pref` is exactly `int`: LLM JSON may
  carry "250"/250.0/true.
- openai SDK 3.x depends on `httpx2` (not `httpx`): build test errors with `httpx2.Response`.
  The SDK client runs with `max_retries=0`: our LLMClient owns retries so the limiter
  and per-episode request counts stay accurate.
- apt's `python3-brotli` 1.0.9 leaks into the venv (system-site-packages): httpx2 then asks
  Groq for `br` and crashes decoding (`process() takes no keyword arguments`). Fixed by
  `brotli>=1.2` in requirements.txt. Offline tests never see real responses: they can't catch it.
- `reasoning_effort="medium"` (both modes): at "low", zero-shot copied r2's baseline lp 100
  (5/5 rejected by the rule-checker; a usable data point for the report), medium chose 300 (3/3).
- Agent prompt gives facts and rules, NOT the baseline's lp values (250/100).
  `Toolbox.call` never raises; apply goes through `Remediator.execute`.
  `Remediator.last_result` carries t_apply/t_verified for the agent's MTTR events.
- `expected_exit(p, lps)` predicts egress from LIVE edge local-prefs (`read_edge_lps`: locPrf
  of each edge's own `peer.type == "external"` path, None if absent). Agents revert by RAISING
  r1 (lp 300/400), so baseline assumptions mispredicted later failovers. `Remediator.lps` is
  injectable (offline tests pass a baseline lambda). Ties -> r1 (lower router-id), verified live.
- Loop state after an applied change follows the verified `res["exit"]` (AgentLoop copies it
  from `Remediator.last_result`), falling back to `expected_exit(proposal)` only for test fakes.
  A no-op agent change (r1 lp 200 while r2 is at 300) must leave the state DEGRADED.
  AgentLoop won't re-ask the LLM for 30s after an episode that changed nothing (quota).
- Agent may change r1 OR r2: per-run reset must clear seq 5 on both
  (`reset_edges` in tests/test_phase5.py).
- Local SLM (Phase 6): Ollama 0.40.21 per user in `~/.local/ollama` (GPU libs excluded at
  extract: 80 MB), model `qwen2.5:3b` in `~/.ollama`. `ollama serve` is started by hand; SLM
  tests skip when it is down. `make_llm("groq"|"local")` builds the client; local sends NO
  `reasoning_effort` (Ollama: 400 "does not support thinking"), never-blocking limiter,
  timeout 120s, max_retries=1 (a dead/slow server must not blind the loop ~12 min), make_llm loads .env first. CPU latency: ~9s cold, ~2-5s warm per request; ReAct episodes 16-48s.
- SLM outcomes (loss ramp, real net, 3 runs): never failed over by itself. Zero-shot proposes
  r1 lp 200 (rejected while r1-r4 is degraded); ReAct ends rejected/no_action after 4-5 requests.
  Safe throughout: the rule-checker blocked every harmful proposal.
- BGP timers 3/9: sustained 40% loss (last loss_ramp step) can drop the r1-r4 session, and BGP
  fails over BY ITSELF (seen once: path on r2 at 63s with no applied change; back 2s after
  clear). Phase 7 must attribute MTTR to `applied` events, never to path observations alone.
- Phase 7 runner: `experiments/run.py` (campaign/outcome/collect modules). Assignment spec =
  `docs/Screenshot from 2026-12-09 16-2*.png` (3 faults x zero-shot vs ReAct x 10 runs, vs static
  BFD/BGP, static script, local SLM). Gradual fault = netem delay 50ms + loss 5/10/20/40%.
- fping in `-c` mode defaults its reply timeout to the `-p` period (10 ms): any RTT > 10 ms read
  as 100% loss. Probe now passes `-t 1000` (found by the Phase 7 pilot, test_net_probe_under_delay).
- Outcome attribution: a path move counts for the loop only if its applied change happened while
  traffic was not yet on that exit; "reached" = held 5 s. Gradual failover is searched from t_fault
  (a loop acting before the 10% step gets a negative time).
- bfdd works in the Mininet netns (peers up ~1.4 s). Static BFD under 40% loss flaps the session:
  the path oscillated 12 times and never held 5 s on r2 (pilot). BFD is on ONLY in static runs.
- `experiments/out/` is written by root: delete with sudo-python or use a new `--out` file.
- Path watcher samples r3 every 0.1 s, started AFTER make_loop: at 0.5 s with a method-dependent
  phase, flap MTTR read static 0.06 s vs loops 0.49 s (artifact; now 0.13 vs 0.15 s).
- Flap success = final egress only (spec); `backup_while_up_s` reports time held on r2 over a
  healthy r1-r4 (threshold pilot 17.8 s, static 3.6 s). `path_changes` counts [t_fault, t_end].
- Runner: a loop thread alive after join(300) -> exit 2 (rerun resumes); every-LLM-call-unreachable
  (conn error/5xx) -> run "error" (retried); exceptions in one run are recorded, campaign goes on;
  reset() fails if a seq 5 survives on an edge.
- Pilot (1 run/cell): threshold gradual 14.9 s / metric 7.4 s; groq-zeroshot 13.7 / 8.4 s;
  groq-react gradual 19.9 s, metric FAILED (applied no-op r1 lp 200 twice); SLM failed gradual and
  metric; every method passes flap (protocol fast-failover). Groq smoke 798 ms. gpt-oss can 400
  "Tool choice is required, but model did not call a tool" (recorded as llm_error).
- Shared test helpers/fixture (`wait_for`, `six_net`, PRIMARY) live in `tests/conftest.py`.
- Dev-only: Claude can iterate without sudo using a user-namespace sandbox
  (`unshare -Urnm`, tmpfs over /var/run/frr,/etc/frr,/var/tmp,/tmp, bind-mounted
  passwd/group mapping frr→uid 0). Final proof must still be a real `sudo` run.

## Roadmap
- [x] **Phase 0:** env check, repo scaffold, venv, this file.
- [x] **Phase 1** (7/7 tests pass as real root, 2026-10-29): 2-router testbed `h1–R1(65001)–R2(65002)–h2`, eBGP;
  `gateway/vtysh.py` (vtysh, get_best_path, snapshot/restore_config,
  apply_local_pref); `tests/test_phase1.py`.
- [x] **Phase 2** (13/13 tests incl. Phase 1 pass as real root, 2026-11-19):
  `topo/six_router.py`, `topo/frr.py`, `tests/test_phase2.py`.
- [x] **Phase 3** (18/18 tests pass as real root, 2026-11-19): `telemetry/probe.py`
  (get_link_packet_loss), `faults/inject.py` (loss ramp, metric error lp 300, link flap).
- [x] **Phase 4** (51/51 tests incl. Phase 1–3 pass as real root, 2026-12-03):
  `gateway/remediate.py` (shared `Remediator`: rule_check/execute), `baselines/threshold.py`
  (`ThresholdLoop`), `tests/test_phase4.py`.
- [x] **Phase 5** (103/103 incl. live Groq + real network, as real root, 2026-12-09.
  Live loss ramp: react failover 20.6s / revert 43.7s, 4 requests; zeroshot 18.6s / 42.7s,
  3 requests): `agent/llm.py` (LLMClient + RateLimiter), `agent/tools.py`
  (Toolbox), `agent/agent.py` (zero-shot/ReAct), `agent/loop.py` (AgentLoop), `tests/test_phase5.py`.
- [x] **Phase 6** (116/116 incl. live Groq + live SLM + real network, as real root,
  2026-12-09): `agent/llm.py` (`make_llm`, local backend), `tests/test_phase6.py`, README setup.
- [x] **Phase 7** (146/146 incl. live Groq + SLM + real network, as real root, 2026-12-09;
  pilot 18/18 cells ok): `experiments/` (run.py, campaign.py, outcome.py, collect.py),
  hooks in llm/threshold/inject/six_router/probe, `tests/test_phase7.py`. Full campaign:
  `sudo -n .venv/bin/python experiments/run.py --runs 10` (~7 h, Groq quota -> 2 days).
- [ ] **Phase 8:** analysis. `experiments/analyze.py <jsonl...> --out <dir>` (built on pilot data,
  `tests/test_phase8.py`): recomputes outcomes, last "ok" per run_id wins, writes summary.md/csv +
  mttr.png. Pilot flap 0.49 s rows for LLM methods are the old 0.5 s sampler (pilot2). Remaining:
  run on the real campaign, report text.
