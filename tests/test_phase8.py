"""Phase 8: the analysis aggregates recomputed outcomes per method x fault."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from experiments import analyze  # noqa: E402

PRI, BAK = "10.255.0.1", "10.255.0.2"


def run(i, t_ver, status="ok"):
    # gradual, loop fails over at t_ver (violation at 10) and reverts after the clear
    return {"type": "run", "run_id": f"gradual:threshold:{i}", "status": status, "method": "threshold",
            "fault": "gradual", "t_fault": 0.0, "t_violation": 10.0, "t_clear": 90.0, "t_end": 150.0,
            "marks": [], "path": [{"t": 0, "nh": PRI}, {"t": t_ver, "nh": BAK}, {"t": 95, "nh": PRI}],
            "events": [{"event": "applied", "exit": "r2", "t_apply": t_ver - 1, "t_verified": t_ver},
                       {"event": "applied", "exit": "r1", "t_apply": 94, "t_verified": 95}],
            "iperf": [{"t": t, "bps": 100.0 if t < 0 else 50.0} for t in range(-8, 150)],
            "cpu": [], "llm_calls": []}


def test_summary_from_jsonl(tmp_path):
    f = tmp_path / "c.jsonl"
    lines = [run(0, 20), run(1, 30), run(2, 24), run(2, 99, status="error"), {"type": "meta"}]
    f.write_text("\n".join(json.dumps(x) for x in lines) + "\ncut-off{")
    assert analyze.main([str(f), "--out", str(tmp_path / "r")]) == 0
    (r,) = analyze.summarize(analyze.load([str(f)]))
    assert (r["n"], r["success"], r["mttr_med_s"], r["mttr_mean_s"]) == (3, 3, 14, 14.67)  # 10, 20, 14 after t_violation
    assert r["throughput_ratio_med"] == 0.5
    assert (tmp_path / "r" / "mttr.png").exists() and "| threshold | 3 | 3/3 (100%) |" in (tmp_path / "r" / "summary.md").read_text()
