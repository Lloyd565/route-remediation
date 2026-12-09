"""Campaign bookkeeping: which runs exist, which are still to do, and in what order.

The JSONL file IS the state. A run counts as done only when its line says "ok", so a
run cut short (crash, Ctrl-C, Groq daily quota) is simply done again next invocation.
"""
import json
import os
from pathlib import Path

METHODS = ("static", "threshold", "groq-zeroshot", "groq-react", "slm-zeroshot", "slm-react")
FAULTS = ("gradual", "metric", "flap")


def run_id(fault, method, i):
    return f"{fault}:{method}:{i}"


def is_groq(method):
    return method.startswith("groq-")


def completed(path):
    done = set()
    try:
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:  # blank, or a line cut off by a kill mid-write
                    continue
                if r.get("type") == "run" and r.get("status") == "ok":
                    done.add(r["run_id"])
    except FileNotFoundError:
        pass
    return done


def pending(faults, methods, runs, done):
    """[(fault, method, i)] still to run. Groq methods go last within each fault: they
    are the ones that can hit the daily quota and stop early."""
    order = [m for m in methods if not is_groq(m)] + [m for m in methods if is_groq(m)]
    return [(f, m, i) for f in faults for m in order for i in range(runs)
            if run_id(f, m, i) not in done]


def next_runs(runs, groq_blocked):
    return [r for r in runs if not (groq_blocked and is_groq(r[1]))]


def is_daily_quota(episodes):
    return any(str(ep.get("error") or "").startswith("daily quota") for ep in episodes)


def append(path, rec):
    """One line per record, flushed to disk: a later crash cannot lose a finished run."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")
        f.flush()
        os.fsync(f.fileno())
