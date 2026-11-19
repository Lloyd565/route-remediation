"""Phase 1 testbed:  h1 -- r1 (AS65001) -- r2 (AS65002) -- h2, eBGP r1<->r2.

Interactive:  sudo .venv/bin/python topo/two_router.py
Per-router FRR isolation (-N pathspace) is explained in topo/frr.py.
"""
import os
import sys

from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.net import Mininet

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from topo.frr import Router, start_frr, stop_frr  # noqa: E402

ROUTERS = {
    "r1": dict(asn=65001, rid="1.1.1.1", lan="10.0.1.0/24", peer=("10.0.12.2", 65002)),
    "r2": dict(asn=65002, rid="2.2.2.2", lan="10.0.2.0/24", peer=("10.0.12.1", 65001)),
}


def bgpd_conf(name, r):
    peer_ip, peer_as = r["peer"]
    return f"""hostname {name}
router bgp {r['asn']}
 bgp router-id {r['rid']}
 ! FRR >= 7.4 drops eBGP routes without an explicit policy (RFC 8212).
 no bgp ebgp-requires-policy
 neighbor {peer_ip} remote-as {peer_as}
 ! Fast timers: lab convergence in seconds instead of minutes.
 neighbor {peer_ip} timers 3 9
 address-family ipv4 unicast
  network {r['lan']}
 exit-address-family
"""


def start():
    net = Mininet(controller=None)
    h1 = net.addHost("h1", ip="10.0.1.10/24", defaultRoute="via 10.0.1.1")
    h2 = net.addHost("h2", ip="10.0.2.10/24", defaultRoute="via 10.0.2.1")
    r1 = net.addHost("r1", cls=Router, ip=None)
    r2 = net.addHost("r2", cls=Router, ip=None)
    net.addLink(h1, r1, params2={"ip": "10.0.1.1/24"})
    net.addLink(r1, r2, params1={"ip": "10.0.12.1/30"}, params2={"ip": "10.0.12.2/30"})
    net.addLink(r2, h2, params1={"ip": "10.0.2.1/24"})
    net.start()
    for name, r in ROUTERS.items():
        start_frr(net[name], {"zebra": f"hostname {name}\n", "bgpd": bgpd_conf(name, r)})
    return net


def stop(net):
    for name in ROUTERS:
        stop_frr(name)
    net.stop()


if __name__ == "__main__":
    setLogLevel("info")
    net = start()
    try:
        CLI(net)
    finally:
        stop(net)
