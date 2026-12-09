"""Phase 3 fault injection on the six-router topology.

Three faults, each with an explicit clear():
  1. loss_ramp     gradual netem loss on a link (primary degrades slowly)
  2. metric_error  operator mistake: backup local-pref set to 300 in the BASELINE
                   route-map, so egress moves to the backup while every link is healthy
  3. link_flap     link down/up cycles

Blocking faults (ramp, flap) take a threading.Event so an experiment can run them
in a thread and stop them early. All shell work goes through netexec (one process
per call), so a fault thread never collides with telemetry probes on the same node.
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway.vtysh import vtysh  # noqa: E402
from telemetry.probe import link_ends, netexec  # noqa: E402
from topo.six_router import WAN_POLICY  # noqa: E402


def _node(net, intf):
    return net[intf.split("-")[0]]


# --- 1. loss ramp -------------------------------------------------------------

def set_loss(net, intf, pct, delay_ms=0):
    # netem on the local egress of `intf`: hits h1->h2 traffic (in scope) and the
    # probe's echo requests, so get_link_packet_loss sees it. delay_ms: the T06
    # slide's ">50 ms, 5 %" degradation (Phase 7); 0 keeps the Phase 3 command.
    delay = f"delay {delay_ms}ms " if delay_ms else ""
    netexec(_node(net, intf), f"tc qdisc replace dev {intf} root netem {delay}loss {pct}%")


def clear_loss(net, intf):
    netexec(_node(net, intf), f"tc qdisc del dev {intf} root")  # no-op error if none


def loss_ramp(net, intf="r1-r4", steps=(2, 5, 10, 20, 40), hold_s=10, stop=None, delay_ms=0):
    """Raise loss step by step, holding each for hold_s. Leaves the last step
    applied (a degraded link stays degraded); call clear_loss() to end the fault."""
    stop = stop or threading.Event()
    for pct in steps:
        set_loss(net, intf, pct, delay_ms)
        if stop.wait(hold_s):
            return


# --- 2. metric error ----------------------------------------------------------

def _wan(net, intf):
    """'r2-r5' -> (router, eBGP neighbor IP, baseline route-map, baseline lp)."""
    router, peer_ip = link_ends(net, intf)
    name, lp = WAN_POLICY[(router.name, intf.split("-")[1])]
    return router.name, peer_ip, name, lp


def _set_baseline_lp(router, peer_ip, route_map, lp):
    # Edits the baseline entry (seq 100), NOT the remediation slot (seq 5):
    # the mistake lives in the config the remediation must override.
    vtysh(router, "configure terminal", f"route-map {route_map} permit 100",
          f"set local-preference {lp}", "end", f"clear bgp ipv4 unicast {peer_ip} soft in")


def metric_error(net, intf="r2-r5", lp=300):
    router, peer_ip, name, _ = _wan(net, intf)
    _set_baseline_lp(router, peer_ip, name, lp)


def clear_metric_error(net, intf="r2-r5"):
    router, peer_ip, name, lp = _wan(net, intf)
    _set_baseline_lp(router, peer_ip, name, lp)


# --- 3. link flap -------------------------------------------------------------

def link_flap(net, intf="r1-r4", count=3, down_s=3, up_s=10, stop=None):
    """Take `intf` down/up `count` times. Always ends with the link up."""
    stop = stop or threading.Event()
    node = _node(net, intf)
    try:
        for _ in range(count):
            netexec(node, f"ip link set {intf} down")
            if stop.wait(down_s):
                return
            netexec(node, f"ip link set {intf} up")
            if stop.wait(up_s):
                return
    finally:
        netexec(node, f"ip link set {intf} up")


def clear_flap(net, intf="r1-r4"):
    netexec(_node(net, intf), f"ip link set {intf} up")


# --- static BFD/BGP baseline (Phase 7) ------------------------------------------

BFD_LINKS = ("r1-r4", "r4-r1", "r2-r5", "r5-r2")  # both ends of each eBGP session


def bfd(net, on):
    """Enable/disable BFD on the two eBGP WAN sessions (both ends: BFD needs a peer).

    Only the "static" experiment method turns it on: left on, BFD would fail over by
    itself during other methods' runs and muddy who resolved the fault.
    """
    for intf in BFD_LINKS:
        router, peer_ip = link_ends(net, intf)
        vtysh(router.name, "configure terminal", "router bgp",
              f"{'' if on else 'no '}neighbor {peer_ip} bfd", "end")
