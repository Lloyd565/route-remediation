"""Phase 2 target topology.

            AS65001 (OSPF + iBGP full mesh)       AS65002
    h1 -- r3 ---- r1 ========================== r4 --.
            \\                  primary, lp 200        \\
             \\                                        r6 (AS65004) -- h2
              r2 ========================== r5 ------'
                        backup, lp 100          AS65003

Interactive:  sudo .venv/bin/python topo/six_router.py
Per-router FRR isolation (-N pathspace) is explained in topo/frr.py.

Addressing is mechanical so it can be derived from names during debugging:
  link a-b on subnet S: router rN gets S.N, a host gets S.10
  loopback of rN: 10.255.0.N/32 (router-id, iBGP endpoint)
  interface names: "<self>-<peer>" (e.g. r1-r4). Phase 3 faults and
  get_link_packet_loss() address links by these names.
"""
import os
import sys

from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.net import Mininet

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from topo.frr import Router, start_frr, stop_frr  # noqa: E402

ASN = {"r1": 65001, "r2": 65001, "r3": 65001, "r4": 65002, "r5": 65003, "r6": 65004}
INTERNAL = [r for r, a in ASN.items() if a == 65001]
LINKS = [  # (a, b, /24 subnet prefix)
    ("h1", "r3", "10.0.1"),
    ("r3", "r1", "10.1.13"),
    ("r3", "r2", "10.1.23"),
    ("r1", "r4", "10.2.14"),  # primary WAN
    ("r2", "r5", "10.2.25"),  # backup WAN
    ("r4", "r6", "10.3.46"),
    ("r5", "r6", "10.3.56"),
    ("r6", "h2", "10.0.2"),
]
NETWORKS = {"r3": "10.0.1.0/24", "r6": "10.0.2.0/24"}  # LANs originated into BGP
# Baseline egress policy (edge router, eBGP peer) -> (route-map, local-pref).
# Seq 100: gateway.apply_local_pref owns seq 5 in these maps (see its docstring).
BFD_ROUTERS = ("r1", "r2", "r4", "r5")  # ends of the two eBGP WAN sessions
WAN_POLICY = {("r1", "r4"): ("ISP-A-IN", 200), ("r2", "r5"): ("ISP-B-IN", 100)}


def ip(node, subnet):
    return f"{subnet}.{node[1:] if node.startswith('r') else 10}"


def loopback(r):
    return f"10.255.0.{r[1:]}"


def ospfd_conf(r):
    lines = [f"hostname {r}"]
    for a, b, _ in LINKS:
        if r in (a, b) and a in INTERNAL and b in INTERNAL:
            peer = b if r == a else a
            lines += [f"interface {r}-{peer}",
                      # veth links are point-to-point: skips DR election, whose
                      # wait timer would add ~40s to every start.
                      " ip ospf network point-to-point",
                      " ip ospf hello-interval 1",
                      " ip ospf dead-interval 4"]
    lines += ["router ospf", f" ospf router-id {loopback(r)}",
              # OSPF carries only infrastructure (links + loopbacks); customer
              # prefixes stay in BGP.
              " network 10.1.0.0/16 area 0", f" network {loopback(r)}/32 area 0"]
    return "\n".join(lines) + "\n"


def bgpd_conf(r):
    nbrs = []  # (ip, remote-as, is_ibgp, wan-policy or None)
    if r in INTERNAL:
        nbrs += [(loopback(p), ASN[p], True, None) for p in INTERNAL if p != r]
    for a, b, subnet in LINKS:
        if r in (a, b):
            peer = b if r == a else a
            if peer in ASN and ASN[peer] != ASN[r]:
                nbrs.append((ip(peer, subnet), ASN[peer], False, WAN_POLICY.get((r, peer))))

    lines = [f"hostname {r}", f"router bgp {ASN[r]}", f" bgp router-id {loopback(r)}",
             # FRR >= 7.4 drops eBGP routes without an explicit policy (RFC 8212).
             " no bgp ebgp-requires-policy"]
    for nip, asn, ibgp, _ in nbrs:
        lines += [f" neighbor {nip} remote-as {asn}",
                  # Fast timers: lab convergence in seconds instead of minutes.
                  f" neighbor {nip} timers 3 9"]
        if ibgp:
            # Session between loopbacks survives any single internal link failure.
            lines.append(f" neighbor {nip} update-source lo")
    lines.append(" address-family ipv4 unicast")
    if r in NETWORKS:
        lines.append(f"  network {NETWORKS[r]}")
    for nip, _, ibgp, policy in nbrs:
        if ibgp:
            # Edge routers must rewrite the eBGP next hop: r3 has no route to
            # the ISP link subnets (they are not in OSPF).
            lines.append(f"  neighbor {nip} next-hop-self")
        if policy:
            lines.append(f"  neighbor {nip} route-map {policy[0]} in")
    lines.append(" exit-address-family")
    for (rr, _), (name, lp) in WAN_POLICY.items():
        if rr == r:
            lines += [f"route-map {name} permit 100", f" set local-preference {lp}"]
    return "\n".join(lines) + "\n"


def start():
    net = Mininet(controller=None)
    for n in ASN:
        net.addHost(n, cls=Router, ip=None)
    net.addHost("h1", ip="10.0.1.10/24", defaultRoute="via 10.0.1.3")
    net.addHost("h2", ip="10.0.2.10/24", defaultRoute="via 10.0.2.6")
    for a, b, subnet in LINKS:
        net.addLink(a, b, intfName1=f"{a}-{b}", intfName2=f"{b}-{a}",
                    params1={"ip": f"{ip(a, subnet)}/24"}, params2={"ip": f"{ip(b, subnet)}/24"})
    net.start()
    for r in ASN:
        net[r].cmd(f"ip addr add {loopback(r)}/32 dev lo")
        confs = {"zebra": f"hostname {r}\n"}
        if r in INTERNAL:
            confs["ospfd"] = ospfd_conf(r)
        confs["bgpd"] = bgpd_conf(r)
        if r in BFD_ROUTERS:
            # Idle until a session asks for it: only the Phase 7 static baseline does.
            confs["bfdd"] = f"hostname {r}\n"
        start_frr(net[r], confs)
    return net


def stop(net):
    for r in ASN:
        stop_frr(r)
    net.stop()


if __name__ == "__main__":
    if "--print-config" in sys.argv:  # inspect generated configs without root
        for r in ASN:
            print(f"===== {r}\n" + (ospfd_conf(r) if r in INTERNAL else "") + bgpd_conf(r))
        sys.exit()
    setLogLevel("info")
    net = start()
    try:
        CLI(net)
    finally:
        stop(net)
