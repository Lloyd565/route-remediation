"""Phase 8: tables and figures from campaign JSONL files.

    .venv/bin/python experiments/analyze.py experiments/out/campaign.jsonl --out experiments/report

Outcomes are RECOMPUTED from each run's raw record with the current outcome.py, so a
definition fix applies to old data too. Per run_id only the last "ok" line counts
(a retried run supersedes earlier attempts). Writes summary.md, summary.csv, mttr.png.
"""
import argparse
import csv
import json
import os
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from experiments.campaign import FAULTS, METHODS  # noqa: E402
from experiments.outcome import outcome  # noqa: E402

# Fixed categorical order (dataviz reference palette, slots 1-6): colour follows the method.
COLOR = dict(zip(METHODS, ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")))


def load(paths):
    runs = {}
    for p in paths:
        with open(p) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("type") == "run" and r.get("status") == "ok":
                    r["outcome"] = outcome(r)
                    runs[r["run_id"]] = r
    return list(runs.values())


def _med(xs):
    xs = [x for x in xs if x is not None]
    return round(st.median(xs), 2) if xs else None


def _iqr(xs):
    xs = sorted(x for x in xs if x is not None)
    if len(xs) < 4:
        return None
    q = st.quantiles(xs, n=4)
    return round(q[2] - q[0], 2)


def _window_mean(samples, key, a, b):
    xs = [s[key] for s in samples if a <= s["t"] < b]  # half-open: baseline excludes t_fault
    return st.mean(xs) if xs else None


def row(fault, method, rs):
    os_ = [r["outcome"] for r in rs]
    # MTTR only over successful runs: a failed run has no recovery time to report.
    mttr = [o["mttr_s"] for o in os_ if o["success"]]
    calls = [len(r.get("llm_calls", [])) for r in rs]
    toks = [sum((c.get("prompt_tokens") or 0) + (c.get("completion_tokens") or 0)
                for c in r.get("llm_calls", [])) for r in rs]
    lat = [c["latency_s"] for r in rs for c in r.get("llm_calls", [])
           if c.get("status") == "ok" and c.get("latency_s") is not None]
    tput = []
    for r in rs:
        base = _window_mean(r.get("iperf", []), "bps", r["t_fault"] - 8, r["t_fault"])
        during = _window_mean(r.get("iperf", []), "bps", r["t_fault"], r["t_end"])
        if base and during is not None:
            tput.append(during / base)
    return {
        "fault": fault, "method": method, "n": len(rs),
        "effective": sum(o["fault_effective"] for o in os_),
        "success": sum(o["success"] for o in os_),
        "success_pct": round(100 * sum(o["success"] for o in os_) / len(rs)),
        "mttr_mean_s": round(st.mean(mttr), 2) if mttr else None,
        "mttr_med_s": _med(mttr), "mttr_iqr_s": _iqr(mttr),
        "mttr_min_s": min(mttr) if mttr else None, "mttr_max_s": max(mttr) if mttr else None,
        "protocol_rescue": sum(o["protocol_rescue"] for o in os_),
        "backup_while_up_med_s": _med([o.get("backup_while_up_s") for o in os_]),
        "path_changes_med": _med([o["path_changes"] for o in os_]),
        "applied_med": _med([o["applied"] for o in os_]),
        "rejected_med": _med([o["rejected"] for o in os_]),
        "rolled_back": sum(o["rolled_back"] for o in os_),
        "llm_requests_med": _med(calls) if any(calls) else None,
        "llm_tokens_med": _med(toks) if any(toks) else None,
        "llm_latency_med_s": _med(lat),
        # inference overhead per incident (run): time spent waiting on the model, all calls
        "llm_time_med_ms": _med([1000 * sum(c["latency_s"] or 0 for c in r.get("llm_calls", []))
                                 for r in rs]) if any(calls) else None,
        "cpu_med_pct": _med([_window_mean(r.get("cpu", []), "pct", r["t_fault"], r["t_end"]) for r in rs]),
        "throughput_ratio_med": _med(tput),
    }


def summarize(runs):
    out = []
    for f in FAULTS:
        for m in METHODS:
            rs = [r for r in runs if r["fault"] == f and r["method"] == m]
            if rs:
                out.append(row(f, m, rs))
    return out


def fmt(v):
    return "–" if v is None else str(v)


def markdown(rows):
    cols = [("method", "Method"), ("n", "n"), ("success", "Success"), ("mttr_mean_s", "MTTR mean (s)"), ("mttr_med_s", "MTTR med (s)"),
            ("mttr_iqr_s", "IQR"), ("protocol_rescue", "Protocol rescue"),
            ("backup_while_up_med_s", "On backup, primary up (s)"), ("path_changes_med", "Path changes"),
            ("applied_med", "Applied"), ("rejected_med", "Rejected"), ("llm_requests_med", "LLM req"),
            ("llm_tokens_med", "Tokens"), ("llm_latency_med_s", "LLM latency (s)"),
            ("llm_time_med_ms", "LLM time/incident (ms)"),
            ("cpu_med_pct", "CPU %"), ("throughput_ratio_med", "Throughput ratio")]
    lines = []
    for f in FAULTS:
        fr = [r for r in rows if r["fault"] == f]
        if not fr:
            continue
        lines += [f"## {f}", "", "| " + " | ".join(h for _, h in cols) + " |",
                  "|" + "---|" * len(cols)]
        for r in fr:
            cells = [f"{r['success']}/{r['n']} ({r['success_pct']}%)" + (f" ({r['effective']} effective)"
                                                   if r["effective"] < r["n"] else "")
                     if k == "success" else fmt(r[k]) for k, _ in cols]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    return "\n".join(lines)


def plot_mttr(runs, path):
    """One panel per fault: each successful run's MTTR as a dot, median as a bar tick.
    Failed runs are counted under the method name, not plotted (they have no MTTR)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    faults = [f for f in FAULTS if any(r["fault"] == f for r in runs)]
    fig, axes = plt.subplots(1, len(faults), figsize=(4.2 * len(faults), 3.8), squeeze=False)
    for ax, f in zip(axes[0], faults):
        ms = [m for m in METHODS if any(r["fault"] == f and r["method"] == m for r in runs)]
        for k, m in enumerate(ms):
            rs = [r for r in runs if r["fault"] == f and r["method"] == m]
            ys = [r["outcome"]["mttr_s"] for r in rs if r["outcome"]["success"]]
            ax.scatter([k] * len(ys), ys, s=64, color=COLOR[m], edgecolor="white", linewidth=2, zorder=3)
            if ys:
                ax.hlines(st.median(ys), k - 0.3, k + 0.3, color="#333333", linewidth=2, zorder=4)
        ax.set_xticks(range(len(ms)))
        ax.set_xticklabels([f"{m}\n{sum(r['outcome']['success'] for r in runs if r['fault'] == f and r['method'] == m)}"
                            f"/{sum(r['fault'] == f and r['method'] == m for r in runs)} ok" for m in ms],
                           rotation=45, ha="right", rotation_mode="anchor", fontsize=8)
        ax.set_ylim(bottom=0)  # a zero baseline keeps ratios between methods honest
        ax.set_title(f, fontsize=11, loc="left")
        ax.set_ylabel("MTTR (s)" if f == faults[0] else "")
        ax.grid(axis="y", color="#e5e5e5", linewidth=0.8)
        ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
    fig.suptitle("MTTR per method (dots = successful runs, bar = median)", fontsize=11, x=0.01, ha="left")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", default="experiments/report")
    a = ap.parse_args(argv)
    runs = load(a.files)
    rows = summarize(runs)
    os.makedirs(a.out, exist_ok=True)
    md = markdown(rows)
    with open(os.path.join(a.out, "summary.md"), "w") as f:
        f.write(f"# Experiment summary ({len(runs)} runs from {', '.join(a.files)})\n\n{md}")
    with open(os.path.join(a.out, "summary.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["fault"])
        w.writeheader()
        w.writerows(rows)
    if runs:
        plot_mttr(runs, os.path.join(a.out, "mttr.png"))
    print(md)
    print(f"wrote {a.out}/summary.md, summary.csv, mttr.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
