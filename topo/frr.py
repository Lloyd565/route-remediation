"""One isolated FRR instance per Mininet router. Shared by every topology.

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
  namespace. That is what makes zebra see the router's interfaces and install
  routes into its kernel table.
* vtysh, on the other hand, only needs the unix socket, which is a filesystem
  object. It works from the host namespace, so gateway/vtysh.py (and later the
  agent) never has to enter a node.
* Config files are passed explicitly (-f) from CONF_DIR/<router>/, so we never
  touch /etc/frr. vtysh/frr-reload use the same dir via --config_dir/--confdir.
"""
import glob
import os
import shutil
import signal
import sys

from mininet.node import Node

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway.vtysh import CONF_DIR  # noqa: E402

FRR_BIN = "/usr/lib/frr"
RUN_DIR = "/var/run/frr"  # FRR's compiled-in rundir; -N appends /<name>


class Router(Node):
    def config(self, **params):
        super().config(**params)
        self.cmd("sysctl -qw net.ipv4.ip_forward=1")  # per-netns setting


def stop_frr(name):
    """Kill this router's daemons via their pid files (idempotent, also clears stale runs)."""
    for pidfile in glob.glob(f"{RUN_DIR}/{name}/*.pid"):
        try:
            with open(pidfile) as f:
                os.kill(int(f.read()), signal.SIGTERM)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass
    shutil.rmtree(f"{RUN_DIR}/{name}", ignore_errors=True)
    shutil.rmtree(f"{CONF_DIR}/{name}", ignore_errors=True)


def start_frr(node, confs):
    """Start FRR on `node`. confs = {daemon: config text}, in start order (zebra first)."""
    name = node.name
    stop_frr(name)
    conf, run = f"{CONF_DIR}/{name}", f"{RUN_DIR}/{name}"
    for d in (conf, run):
        os.makedirs(d)
        # Daemons drop privileges to user frr after start; they must be able to
        # write pid/sockets/logs here.
        shutil.chown(d, "frr", "frr")
    # vtysh.conf must exist (else a warning on every call) and set the hostname:
    # otherwise vtysh adds the HOST's hostname to show running-config, which
    # would leak into snapshots/rollbacks.
    files = {"vtysh": f"hostname {name}\n", **confs}
    for d, text in files.items():
        with open(f"{conf}/{d}.conf", "w") as f:
            f.write(text)
    # zebra first: the routing daemons connect to its zserv.api on start.
    for d in confs:
        pidfile = f"{run}/{d}.pid"
        out = node.cmd(f"{FRR_BIN}/{d} -d -N {name} -f {conf}/{d}.conf "
                       f"-i {pidfile} --log file:{conf}/{d}.log")
        if not os.path.exists(pidfile):
            raise RuntimeError(f"{name}: {d} failed to start: {out}")
