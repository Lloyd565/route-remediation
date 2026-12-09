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

## Local SLM (Phase 6)

Ollama runs per user (no sudo). CPU-only here, so the GPU libraries are skipped
(83 MB instead of ~2.7 GB):

```bash
curl -fLO https://ollama.com/download/ollama-linux-amd64.tar.zst
mkdir -p ~/.local/ollama
tar --zstd -xf ollama-linux-amd64.tar.zst -C ~/.local/ollama \
    --exclude='*cuda*' --exclude='*rocm*' --exclude='*vulkan*' --exclude='*hip*'
~/.local/ollama/bin/ollama serve &          # must be running for Phase 6 live tests
~/.local/ollama/bin/ollama pull qwen2.5:3b  # ~1.9 GB in ~/.ollama
```

Optional overrides in `.env`: `LOCAL_LLM_MODEL` (default `qwen2.5:3b`),
`LOCAL_LLM_URL` (default `http://localhost:11434/v1`).

## Testbeds

```bash
sudo .venv/bin/python topo/two_router.py               # Phase 1: h1-r1-r2-h2
sudo .venv/bin/python topo/six_router.py               # Phase 2: dual-homed WAN, 6 routers
sudo .venv/bin/python -m pytest tests -v -s
# from the host while it runs:  sudo vtysh --config_dir /tmp/frr -N r1
```

## Experiments (Phase 7)

6 methods (`static` BFD/BGP, `threshold`, `groq-zeroshot`, `groq-react`, `slm-zeroshot`,
`slm-react`) × 3 faults (`gradual`, `metric`, `flap`) × N runs, one JSON line per run:

```bash
~/.local/ollama/bin/ollama serve &                                  # for slm-*
sudo -n .venv/bin/python experiments/run.py --dry-run               # what is still to run
sudo -n .venv/bin/python experiments/run.py --runs 10               # full sweep, ~7 h
sudo -n .venv/bin/python experiments/run.py --methods threshold --faults flap --runs 1
```

Output: `experiments/out/campaign.jsonl` (+ `transcripts.jsonl`). Rerunning the same
command skips finished runs, so a crash or Groq's daily quota (200K tokens; the 60 Groq
runs need ~2 days) just means running it again later.

| Dir | Purpose |
|---|---|
| `topo/` | Mininet topologies, one FRR instance per router |
| `gateway/` | vtysh wrapper: show/apply/snapshot/rollback |
| `telemetry/`, `faults/` | probes, fault-injection scripts (Phase 3) |
| `baselines/`, `agent/` | threshold loop (Phase 4), LLM agent (Phase 5–6) |
| `experiments/`, `analysis/` | runner + JSONL logs, analysis (Phase 7–8) |
| `tests/` | acceptance tests per phase |
