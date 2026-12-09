"""Background collectors for one run: r3's path, host CPU, iperf3 throughput.

Each is a plain sampler thread or a parser, so the runner stays a thin orchestrator
and the parsing is testable offline.
"""
import json
import threading
import time


def read_cpu():
    """Aggregate "cpu" line of /proc/stat as a tuple of ints (jiffies)."""
    with open("/proc/stat") as f:
        return tuple(int(x) for x in f.readline().split()[1:])


def cpu_pct(prev, cur):
    """Host-wide busy % between two read_cpu() samples (idle and iowait count as idle).
    Host-wide on purpose: the T06 'CPU offload' metric is about the emulator host, which
    a local SLM competes for."""
    d = [c - p for p, c in zip(prev, cur)]
    total = sum(d)
    idle = d[3] + (d[4] if len(d) > 4 else 0)
    return round(100.0 * (total - idle) / total, 1) if total else 0.0


def parse_iperf(text, t0):
    """iperf3 -J output -> [{t, bps}] per interval; [] if the JSON is cut off (iperf3
    killed early) so a lost throughput trace never fails a run."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return [{"t": t0 + iv["sum"]["end"], "bps": iv["sum"]["bits_per_second"]}
            for iv in data.get("intervals", [])]


def transitions(samples):
    """Keep the first sample and every change of next hop: the path timeline."""
    out = []
    for s in samples:
        if not out or s["nh"] != out[-1]["nh"]:
            out.append({"t": s["t"], "nh": s["nh"]})
    return out


class Sampler:
    """Calls fn() every period_s in a daemon thread; stop() returns [{t, **fn()}].
    A failing fn() is skipped for that tick (e.g. empty vtysh JSON mid-convergence)."""

    def __init__(self, fn, period_s):
        self.fn, self.period_s = fn, period_s
        self.samples, self._stop = [], threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            t0 = time.time()
            try:
                self.samples.append({"t": t0, **self.fn()})
            except Exception:
                pass
            self._stop.wait(max(0.0, self.period_s - (time.time() - t0)))

    def start(self):
        self._t.start()
        return self

    def stop(self):
        self._stop.set()
        self._t.join(5)
        return self.samples
