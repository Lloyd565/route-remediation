"""Phase 7 experiment runner: methods x faults x runs on the six-router network.

    sudo -n .venv/bin/python experiments/run.py --runs 10            # full sweep (~7 h)
    sudo -n .venv/bin/python experiments/run.py --dry-run --runs 2   # what would run
    sudo -n .venv/bin/python experiments/run.py --methods threshold static --faults flap --runs 1

Resumable: every finished run is one JSON line in --out; runs already "ok" there are
skipped, so a crash, Ctrl-C or Groq's daily quota just means "run the same command
again later". Topology is rebuilt per cell (method x fault) and reset to baseline
before every run, so neither methods nor runs can leak state into each other.
"""
import argparse
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from experiments import campaign  # noqa: E402
from experiments.collect import Sampler, cpu_pct, parse_iperf, read_cpu, transitions  # noqa: E402
from experiments.outcome import outcome  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WARMUP_S = 10.0
END_S = {"gradual": 150.0, "metric": 90.0, "flap": 80.0}   # observation end, from t_fault
PATH_PERIOD_S = 0.1   # r3 path watcher; protocol-credited times have this resolution
LOOP_JOIN_S = 300
ZOMBIE = f"loop thread still running after {LOOP_JOIN_S}s"
PRI = "10.255.0.1"
H2_IP = "10.0.2.10"
EPISODE_KEYS = ("mode", "requests", "steps", "latency_s", "prompt_tokens", "completion_tokens",
                "last_status", "error", "applied")


# --- environment checks / metadata ----------------------------------------------------

def ollama_ready():
    from agent.llm import make_llm
    try:
        c = make_llm("local")
        with urllib.request.urlopen(f"{c.base_url}/models", timeout=2) as r:
            return any(m["id"] == c.model for m in json.load(r)["data"])
    except Exception:
        return False


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def smoke(methods):
    """T06 setup step 5: one Groq tool call, latency recorded (target < 800 ms)."""
    if not any(campaign.is_groq(m) for m in methods):
        return None
    from agent.agent import SYSTEM_PROMPT
    from agent.llm import make_llm
    from agent.tools import APPLY_ONLY
    c = make_llm("groq")
    msgs = [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Smoke test: primary r1-r4 at 20% loss, egress via r1."}]
    t0 = time.time()
    try:
        msg, usage = c.chat(msgs, APPLY_ONLY, "required")
        return {"latency_ms": round(1000 * (time.time() - t0)), "tool_call": bool(msg.get("tool_calls")),
                "usage": usage}
    except Exception as e:
        return {"error": str(e)[:300]}


def meta(args, methods):
    from agent.llm import DEFAULT_MODEL, LOCAL_MODEL
    from gateway.remediate import LOSS_HIGH, LOSS_LOW
    commit = subprocess.run(["git", "-c", "safe.directory=*", "-C", ROOT, "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    ollama = None
    with contextlib.suppress(Exception):
        with urllib.request.urlopen("http://localhost:11434/api/version", timeout=2) as r:
            ollama = json.load(r)["version"]
    return {"type": "meta", "t": time.time(), "commit": commit, "argv": sys.argv[1:],
            "methods": methods, "faults": args.faults, "runs": args.runs,
            "groq_model": DEFAULT_MODEL, "local_model": os.environ.get("LOCAL_LLM_MODEL", LOCAL_MODEL),
            "loss_high": LOSS_HIGH, "loss_low": LOSS_LOW, "bgp_timers": "3/9", "bfd": "frr defaults",
            "path_period_s": PATH_PERIOD_S,
            "sysctl": {k: _read(f"/proc/sys/{k.replace('.', '/')}")
                       for k in ("net.core.netdev_max_backlog", "net.ipv4.ip_forward")},
            "ollama": ollama, "smoke": smoke(methods)}


# --- per-run pieces -----------------------------------------------------------------

def reset(net):
    """Back to baseline: no netem, link up, no metric error, no seq 5 on either edge,
    no BFD; then wait for the primary path. False if it does not come back."""
    from faults import inject
    from gateway.vtysh import get_best_path, vtysh
    inject.clear_loss(net, "r1-r4")
    inject.clear_flap(net, "r1-r4")
    inject.clear_metric_error(net)
    inject.bfd(net, False)
    for r, rm in (("r1", "ISP-A-IN"), ("r2", "ISP-B-IN")):
        with contextlib.suppress(Exception):  # absent when nothing was remediated
            vtysh(r, "configure terminal", f"no route-map {rm} permit 5", "end")
        # The suppress above also hides real failures: a seq 5 left behind would mask
        # the next metric error, so check it is really gone.
        if f"route-map {rm} permit 5" in vtysh(r, "show running-config"):
            return False
        vtysh(r, "clear bgp ipv4 unicast * soft in")
    t0 = time.time()
    while time.time() - t0 < 15:
        with contextlib.suppress(Exception):
            if (get_best_path("r3", "10.0.2.0/24") or {}).get("next_hop") == PRI:
                return True
        time.sleep(0.5)
    return False


def make_loop(net, method):
    """(loop or None, llm client or None) for a method; static = protocol only."""
    from agent.agent import Agent
    from agent.llm import make_llm
    from agent.loop import AgentLoop
    from agent.tools import Toolbox
    from baselines.threshold import ThresholdLoop
    from faults import inject
    from gateway.remediate import Remediator
    if method == "static":
        inject.bfd(net, True)
        return None, None
    rem = Remediator(net)
    if method == "threshold":
        return ThresholdLoop(net, rem), None
    backend, mode = method.split("-")
    llm = make_llm("groq" if backend == "groq" else "local")
    return AgentLoop(net, rem, Agent(llm, Toolbox(net, rem), mode=mode)), llm


def _sleep_until(t):
    time.sleep(max(0.0, t - time.time()))


def run_fault(net, fault, t_fault):
    """Run the fixed schedule; returns (t_violation, t_clear, t_end, marks)."""
    from faults import inject
    from telemetry.probe import netexec
    marks, end = [], t_fault + END_S[fault]

    def mark(what):
        marks.append({"t": time.time(), "what": what})
    if fault == "gradual":
        t_violation = None
        for k, pct in enumerate((5, 10, 20, 40)):
            inject.set_loss(net, "r1-r4", pct, delay_ms=50)
            mark(f"loss {pct}% delay 50ms")
            if pct == 10:
                t_violation = marks[-1]["t"]
            _sleep_until(t_fault + 10 * (k + 1))
        _sleep_until(t_fault + 90)
        inject.clear_loss(net, "r1-r4")
        mark("clear")
        t_clear = marks[-1]["t"]
    elif fault == "metric":
        inject.metric_error(net)
        mark("metric error")
        t_violation = marks[-1]["t"]
        _sleep_until(t_fault + 60)
        inject.clear_metric_error(net)
        mark("clear")
        t_clear = marks[-1]["t"]
    elif fault == "flap":
        node = net["r1"]
        for k in range(3):  # same shape as inject.link_flap(count=3, down_s=3, up_s=10)
            netexec(node, "ip link set r1-r4 down")
            mark("down")
            _sleep_until(t_fault + 13 * k + 3)
            netexec(node, "ip link set r1-r4 up")
            mark("up")
            _sleep_until(t_fault + 13 * (k + 1))
        t_violation, t_clear = marks[0]["t"], marks[-1]["t"]
    else:
        raise ValueError(fault)
    _sleep_until(end)
    return t_violation, t_clear, end, marks


def one_run(net, fault, method, i):
    from gateway.vtysh import get_best_path
    rid = campaign.run_id(fault, method, i)
    rec = {"type": "run", "run_id": rid, "method": method, "fault": fault, "i": i,
           "t_start": time.time(), "status": "error", "error": None}
    if not reset(net):
        rec["error"] = "reset: seq 5 left on an edge, or primary path not back within 15s"
        return rec, []
    length = WARMUP_S + END_S[fault]
    iperf = net["h1"].popen(["iperf3", "-c", H2_IP, "-t", str(int(length) + 2), "-i", "1", "-J"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    t_iperf = time.time()
    prev = [read_cpu()]

    def cpu():
        cur = read_cpu()
        pct, prev[0] = cpu_pct(prev[0], cur), cur
        return {"pct": pct}
    cpu_s = Sampler(cpu, 1.0).start()
    loop, llm = make_loop(net, method)
    # Started after make_loop: static's BFD setup (~0.4 s) must not shift its phase.
    path_s = Sampler(lambda: {"nh": (get_best_path("r3", "10.0.2.0/24") or {}).get("next_hop")},
                     PATH_PERIOD_S).start()
    stop = threading.Event()
    t = threading.Thread(target=loop.run, args=(stop,), daemon=True) if loop else None
    if t:
        t.start()
    try:
        time.sleep(WARMUP_S)
        rec["t_fault"] = time.time()
        rec["t_violation"], rec["t_clear"], rec["t_end"], rec["marks"] = run_fault(net, fault, rec["t_fault"])
    finally:
        stop.set()
        if t:
            # An agent episode can be mid-request: wait it out rather than let a live
            # loop touch the next run's network (main exits if it is still alive).
            t.join(LOOP_JOIN_S)
        rec["path"] = transitions(path_s.stop())
        rec["cpu"] = [{"t": s["t"], "pct": s["pct"]} for s in cpu_s.stop()]
        try:
            out, _ = iperf.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            iperf.kill()
            out = ""
        rec["iperf"] = parse_iperf(out or "", t_iperf)
    rec["events"] = [{k: v for k, v in e.items()} for e in (loop.events if loop else [])]
    episodes = getattr(loop, "episodes", [])
    rec["episodes"] = [{k: ep.get(k) for k in EPISODE_KEYS} for ep in episodes]
    rec["llm_calls"] = list(llm.calls) if llm else []
    transcripts = [{"run_id": rid, "episode": k, "messages": ep.get("transcript", [])}
                   for k, ep in enumerate(episodes)]
    if t and t.is_alive():
        rec["error"] = ZOMBIE
    elif campaign.is_daily_quota(rec["episodes"]):
        rec["status"], rec["error"] = "quota", "groq daily quota exhausted"
    elif campaign.backend_down(rec["llm_calls"]):
        rec["error"] = "llm backend unreachable for the whole run"  # an outage, not a result
    else:
        rec["status"] = "ok"
        rec["outcome"] = outcome(rec)
    return rec, transcripts


# --- campaign ------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--methods", nargs="+", default=list(campaign.METHODS), choices=campaign.METHODS)
    ap.add_argument("--faults", nargs="+", default=list(campaign.FAULTS), choices=campaign.FAULTS)
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--out", default=os.path.join(ROOT, "experiments/out/campaign.jsonl"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    methods = list(args.methods)
    if any(m.startswith("slm-") for m in methods) and not ollama_ready():
        print("ollama is not serving the local model: skipping slm-* "
              "(start it: ~/.local/ollama/bin/ollama serve &)")
        methods = [m for m in methods if not m.startswith("slm-")]
    todo = campaign.pending(args.faults, methods, args.runs, campaign.completed(args.out))
    print(f"{len(todo)} pending")
    if args.dry_run or not todo:
        for r in todo:
            print("  " + campaign.run_id(*r))
        return 0
    if os.geteuid() != 0:
        print("needs root: sudo -n .venv/bin/python experiments/run.py ...")
        return 1
    from topo import six_router
    transcripts_path = os.path.join(os.path.dirname(args.out), "transcripts.jsonl")
    campaign.append(args.out, meta(args, methods))
    groq_blocked = False
    cells = []
    for f, m, i in todo:
        if not cells or cells[-1][0] != (f, m):
            cells.append(((f, m), []))
        cells[-1][1].append(i)
    for (fault, method), idx in cells:
        if groq_blocked and campaign.is_groq(method):
            print(f"skip {fault}:{method}: groq daily quota exhausted, rerun tomorrow")
            continue
        print(f"== cell {fault}:{method} ({len(idx)} runs)", flush=True)
        net = six_router.start()
        server = net["h2"].popen(["iperf3", "-s"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(15)  # first convergence (~13 s); reset() then confirms the primary path
            for i in idx:
                try:
                    rec, tr = one_run(net, fault, method, i)
                except Exception:  # e.g. a transient vtysh error: record it, keep going
                    rec, tr = {"type": "run", "run_id": campaign.run_id(fault, method, i),
                               "status": "error", "error": traceback.format_exc()[-500:]}, []
                campaign.append(args.out, rec)
                if rec["status"] == "ok":  # retried runs would otherwise duplicate run_ids
                    for x in tr:
                        campaign.append(transcripts_path, x)
                o = rec.get("outcome") or {}
                print(f"  {rec['run_id']}: {rec['status']} success={o.get('success')} "
                      f"mttr={o.get('mttr_s')} {rec['error'] or ''}", flush=True)
                if rec["error"] == ZOMBIE:
                    # Its thread may still apply a change later, unseen by any record. Only
                    # exiting the process kills it (daemon); rerunning resumes from here.
                    print("stopping: rerun the same command to resume")
                    return 2
                if rec["status"] == "quota":
                    groq_blocked = True
                    break
        finally:
            server.terminate()
            six_router.stop(net)
    return 0


if __name__ == "__main__":
    sys.exit(main())
