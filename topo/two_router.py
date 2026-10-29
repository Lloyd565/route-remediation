"""Phase 1 testbed:  h1 -- r1 (AS65001) -- r2 (AS65002) -- h2, eBGP r1<->r2.

Interactive:  sudo .venv/bin/python topo/two_router.py

How each router gets its OWN FRR instance (classic source of "vtysh talks to the
wrong router" bugs):

* A Mininet node is only a network namespace. All nodes, and the host, share
  one filesystem. FRR's default paths (/var/run/frr/zebra.vty, bgpd.vty,
  zserv.api, *.pid) are therefore shared too. Two zebras started with
  defaults would overwrite each other's sockets, r2's bgpd could connect to
  r1's zebra and install routes into r1's namespace, and a plain `vtysh`
  would reach whichever daemon owns the socket. On this machine that can be
  the host's own system FRR service.
* Fix: start every daemon with `-N <router>` (pathspace). FRR then places the
  pid files, vty sockets and zserv.api in /var/run/frr/<router>/, and
  `vtysh -N <router>` looks only there. The same flag on both sides means no
  cross-talk.
* Daemons are started via node.cmd(), so they run inside the router's network
  namespace. That is what makes zebra see r1's interfaces and install routes
  into r1's kernel table.
* vtysh, on the other hand, only needs the unix socket, which is a filesystem
  object. It works from the host namespace, so gateway/vtysh.py (and later the
  agent) never has to enter a node.
* Config files are passed explicitly (-f) from CONF_DIR/<router>/, so we never
  touch /etc/frr. vtysh/frr-reload use the same dir via --config_dir/--confdir.
"""
import os
import shutil
import signal
import sys

from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.net import Mininet
from mininet.node import Node

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway.vtysh import CONF_DIR  # noqa: E402

FRR_BIN = "/usr/lib/frr"
RUN_DIR = "/var/run/frr"  # FRR's compiled-in rundir; -N appends /<name>
DAEMONS = ("zebra", "bgpd")  # staticd not needed: LANs are connected routes

ROUTERS = {
    "r1": dict(asn=65001, rid="1.1.1.1", lan="10.0.1.0/24", peer=("10.0.12.2", 65002)),
    "r2": dict(asn=65002, rid="2.2.2.2", lan="10.0.2.0/24", peer=("10.0.12.1", 65001)),
}


class Router(Node):
    def config(self, **params):
        super().config(**params)
        self.cmd("sysctl -qw net.ipv4.ip_forward=1")  # per-netns setting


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


def _pidfile(name, d):
    return f"{RUN_DIR}/{name}/{d}.pid"


def stop_frr(name):
    """Kill this router's daemons via their pid files (idempotent, also clears stale runs)."""
    for d in reversed(DAEMONS):
        try:
            with open(_pidfile(name, d)) as f:
                os.kill(int(f.read()), signal.SIGTERM)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass
    shutil.rmtree(f"{RUN_DIR}/{name}", ignore_errors=True)
    shutil.rmtree(f"{CONF_DIR}/{name}", ignore_errors=True)


def start_frr(node, r):
    name = node.name
    stop_frr(name)
    conf, run = f"{CONF_DIR}/{name}", f"{RUN_DIR}/{name}"
    for d in (conf, run):
        os.makedirs(d)
        # Daemons drop privileges to user frr after start; they must be able to
        # write pid/sockets/logs here.
        shutil.chown(d, "frr", "frr")
    files = {"zebra.conf": f"hostname {name}\n", "bgpd.conf": bgpd_conf(name, r),
             # vtysh.conf must exist (else a warning on every call) and set the
             # hostname: otherwise vtysh adds the HOST's hostname to
             # show running-config, which would leak into snapshots/rollbacks.
             "vtysh.conf": f"hostname {name}\n"}
    for fn, text in files.items():
        with open(f"{conf}/{fn}", "w") as f:
            f.write(text)
    for d in DAEMONS:  # zebra first: bgpd connects to its zserv.api on start
        out = node.cmd(f"{FRR_BIN}/{d} -d -N {name} -f {conf}/{d}.conf "
                       f"-i {_pidfile(name, d)} --log file:{conf}/{d}.log")
        if not os.path.exists(_pidfile(name, d)):
            raise RuntimeError(f"{name}: {d} failed to start: {out}")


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
        start_frr(net[name], r)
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
