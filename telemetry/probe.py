"""Link telemetry for the agent's get_link_packet_loss(interface_id) tool.

Why active probing: tc-netem drops packets inside the qdisc, so interface error
counters (`ip -s link`) stay at 0. Loss is only visible to (1) probes that cross
the link and (2) the qdisc's own `dropped` counter (`tc -s qdisc`).
"""
import re
import subprocess

# fping -q summary, e.g. "10.2.14.4 : xmt/rcv/%loss = 100/81/19%, min/avg/max = 0.03/0.06/0.1"
# (the min/avg/max part is missing when nothing came back).
_FPING = re.compile(r"xmt/rcv/%loss = (\d+)/(\d+)/\d+%(?:, min/avg/max = [\d.]+/([\d.]+)/)?")


def netexec(node, cmd, timeout=60):
    """Run `cmd` in `node`'s network namespace as an independent process.

    Not node.cmd(): that shares one shell per node and is not thread-safe, so a
    fault thread and a probe on the same router would corrupt each other's output.
    """
    p = subprocess.run(["mnexec", "-a", str(node.pid), "sh", "-c", cmd],
                       capture_output=True, text=True, timeout=timeout)
    return p.stdout + p.stderr


def link_ends(net, interface_id):
    """'r1-r4' -> (node r1, IP of the far end of that link). Uses Mininet's link
    objects, so it works for any topology regardless of addressing scheme."""
    node = net[interface_id.split("-")[0]]
    link = node.intf(interface_id).link
    far = link.intf2 if link.intf1.name == interface_id else link.intf1
    return node, far.IP()


PROBE_TIMEOUT_MS = 1000


def get_link_packet_loss(net, interface_id, count=100, interval_ms=10):
    """Probe one link from its local end. Returns only what the agent needs.

    100 probes at 10ms = ~1s; at 20% true loss the estimate is +-4% (1 sigma).
    qdisc_dropped is cumulative since the qdisc was created (reset by fault clear).
    """
    node, peer = link_ends(net, interface_id)
    # -t: in -c mode fping's per-reply timeout defaults to the -p period (10 ms), so any
    # RTT above 10 ms (the T06 fault adds 50 ms delay) counted as 100% loss. 1 s is far
    # above any delay we inject and adds at most ~1 s at the end of a lossy probe.
    out = netexec(node, f"fping -c {count} -p {interval_ms} -t {PROBE_TIMEOUT_MS} -q {peer}")
    m = _FPING.search(out)
    if not m:
        raise RuntimeError(f"{interface_id}: unexpected fping output: {out.strip()}")
    sent, rcvd = int(m[1]), int(m[2])
    qdisc = netexec(node, f"tc -s qdisc show dev {interface_id}")
    return {
        "interface": interface_id,
        "peer": peer,
        "link_up": "state UP" in netexec(node, f"ip link show dev {interface_id}"),
        # From raw counts: fping's own % is rounded to an integer.
        "loss_pct": round(100 * (sent - rcvd) / sent, 1),
        "rtt_avg_ms": float(m[3]) if m[3] else None,
        "qdisc_dropped": sum(int(x) for x in re.findall(r"dropped (\d+)", qdisc)),
    }
