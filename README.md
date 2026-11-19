# route-remediation

Closed-loop route remediation (T06, Otomasi Jaringan & SDN). An agent watches a
Mininet + FRRouting network, asks an LLM (Groq) for local-preference changes when
an intent is violated, and applies them only after a local rule-check, atomically
via vtysh, with post-check and rollback. See `CLAUDE.md` for design and roadmap.

## Setup

```bash
python3 -m venv --system-site-packages .venv   # system site: mininet comes from apt
PYTHONNOUSERSITE=1 .venv/bin/pip install -r requirements.txt  # else ~/.local hides missing deps from root
cp .env.example .env                           # fill GROQ_API_KEY (Phase 5+)
```

Requires: Ubuntu 22.04, Mininet 2.3, FRR 8.1 (`apt install frr`), iperf3, fping.

## Testbeds

```bash
sudo .venv/bin/python topo/two_router.py               # Phase 1: h1-r1-r2-h2
sudo .venv/bin/python topo/six_router.py               # Phase 2: dual-homed WAN, 6 routers
sudo .venv/bin/python -m pytest tests -v -s
# from the host while it runs:  sudo vtysh --config_dir /tmp/frr -N r1
```

| Dir | Purpose |
|---|---|
| `topo/` | Mininet topologies, one FRR instance per router |
| `gateway/` | vtysh wrapper: show/apply/snapshot/rollback |
| `telemetry/`, `faults/` | probes, fault-injection scripts (Phase 3) |
| `baselines/`, `agent/` | threshold loop (Phase 4), LLM agent (Phase 5–6) |
| `experiments/`, `analysis/` | runner + JSONL logs, analysis (Phase 7–8) |
| `tests/` | acceptance tests per phase |
