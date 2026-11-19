"""Thin, router-scoped wrapper around vtysh.

Every call targets one router through its FRR *pathspace* (`-N <name>`). The
pathspace selects the socket directory /var/run/frr/<name>/, so a call can never
fall through to another router or to the host's system FRR (see topo/two_router.py
for the full mechanism). Unix sockets live on the filesystem, not inside a
network namespace, so these functions run from the host (root namespace) and
need no Mininet node handle: a router name string is enough.
"""
import ipaddress
import json
import os
import subprocess
import tempfile

VTYSH = "/usr/bin/vtysh"
FRR_RELOAD = "/usr/lib/frr/frr-reload.py"
# Per-router config lives in CONF_DIR/<name>/ (mirrors the -N layout). vtysh and
# frr-reload must use the same dir, otherwise vtysh looks for
# /etc/frr/<name>/vtysh.conf and prints a warning into our output.
CONF_DIR = "/tmp/frr"
DEFAULT_LOCAL_PREF = 100  # FRR default; we never change `bgp default local-preference`


class VtyshError(RuntimeError):
    pass


def _name(node):
    # Accept a Mininet node or a plain name, so tests and the agent can use either.
    return getattr(node, "name", node)


def vtysh(node, *cmds, json_out=False):
    """Run cmds in ONE vtysh process on `node`. json_out expects a single show cmd.

    One process matters: `configure terminal` only persists across -c arguments of
    the same invocation, and it avoids N process spawns per action.
    """
    args = [VTYSH, "--config_dir", CONF_DIR, "-N", _name(node)]
    for c in cmds:
        args += ["-c", c]
    p = subprocess.run(args, capture_output=True, text=True, timeout=30)
    # vtysh exits non-zero when any command fails; the "% ..." message is on stdout.
    if p.returncode != 0:
        raise VtyshError(f"{_name(node)}: vtysh rc={p.returncode}: {(p.stdout + p.stderr).strip()}")
    return json.loads(p.stdout) if json_out else p.stdout


def get_best_path(node, prefix):
    """Best BGP path for prefix as {next_hop, local_pref, as_path}, or None.

    Only these three fields are returned: this is what the agent's tool output will
    carry later, and the raw JSON is ~20x larger (token budget).
    """
    data = vtysh(node, f"show bgp ipv4 unicast {prefix} json", json_out=True)
    for path in data.get("paths", []):
        if path.get("bestpath", {}).get("overall"):
            return {
                "next_hop": path["nexthops"][0]["ip"],
                # FRR omits locPrf when the route carries no LOCAL_PREF attribute
                # (e.g. plain eBGP-learned); bestpath then uses the default, 100.
                "local_pref": path.get("locPrf", DEFAULT_LOCAL_PREF),
                "as_path": path["aspath"]["string"],
            }
    return None


def snapshot_config(node):
    out = vtysh(node, "show running-config")
    # Drop the "Building configuration... / Current configuration:" banner: it is
    # not config, and `vtysh -m -f` (used by frr-reload) rejects it as a command.
    return out.split("Current configuration:\n", 1)[-1]


def restore_config(node, snapshot):
    """Converge running config back to `snapshot`.

    frr-reload.py computes the diff (including `no ...` lines for objects that were
    added later, like our route-map), which is exactly what rollback needs; writing
    that diff by hand would miss cases.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
        f.write(snapshot)
    try:
        # Validate first. frr-reload 8.1 does NOT abort when parsing the target file
        # fails: it treats the target as empty and deletes the whole running config
        # (router bgp included). Observed in testing, so we never hand it a bad file.
        chk = subprocess.run([VTYSH, "--config_dir", CONF_DIR, "-N", _name(node), "-m", "-f", f.name],
                             capture_output=True, text=True, timeout=30)
        if chk.returncode != 0:
            raise VtyshError(f"{_name(node)}: snapshot does not parse, refusing to reload: "
                             f"{(chk.stdout + chk.stderr).strip()}")
        p = subprocess.run(
            ["python3", FRR_RELOAD, "--reload", "--stdout", "--bindir", os.path.dirname(VTYSH),
             "--confdir", CONF_DIR, "--pathspace", _name(node), f.name],
            capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(f.name)
    if p.returncode != 0:
        raise VtyshError(f"{_name(node)}: frr-reload rc={p.returncode}: {(p.stdout + p.stderr).strip()[-2000:]}")


def apply_local_pref(node, neighbor_ip, prefix, value):
    """Set local-pref `value` on `prefix` received from `neighbor_ip`, all-or-nothing.

    Inputs are validated because this will eventually be fed LLM output.
    Atomicity: one vtysh call; if it fails partway, the pre-change snapshot is
    restored so no half-built prefix-list/route-map is left behind.
    """
    neighbor_ip = str(ipaddress.IPv4Address(neighbor_ip))
    prefix = str(ipaddress.IPv4Network(prefix))  # strict: rejects host bits set
    value = int(value)
    if not 0 <= value <= 4294967295:
        raise ValueError(f"local-pref out of range: {value}")

    tag = neighbor_ip.replace(".", "-")
    pl = f"RR-LP-PFX-{tag}"
    # If the neighbor already has an inbound route-map (e.g. the baseline ISP-A-IN
    # setting lp 200), insert our entry INTO it at seq 5 instead of replacing the
    # map: the baseline policy then stays intact for every other prefix.
    # Contract: baseline route-maps use seq > 5; seq 5 belongs to this function.
    info = vtysh(node, f"show bgp neighbors {neighbor_ip} json", json_out=True)
    rm = (info.get(neighbor_ip, {}).get("addressFamilyInfo", {}).get("ipv4Unicast", {})
          .get("routeMapForIncomingAdvertisements"))
    own_map = rm is None
    rm = rm or f"RR-LP-IN-{tag}"
    # ponytail: one managed prefix per neighbor (seq 5 is overwritten on each call).
    # Enough for the h1->h2 egress scope; per-prefix seq numbers if that grows.
    cmds = [
        "configure terminal",
        f"ip prefix-list {pl} seq 5 permit {prefix}",
        f"route-map {rm} permit 5",
        f"match ip address prefix-list {pl}",
        f"set local-preference {value}",
        "exit",
    ]
    if own_map:
        # Route-maps end in an implicit deny: without this entry every other
        # prefix from the neighbor would be dropped. Never added to an existing
        # map: an empty permit there would short-circuit the baseline entries.
        cmds += [f"route-map {rm} permit 1000", "exit"]
    cmds += [
        "router bgp",  # no ASN: FRR enters the (single) default instance
        "address-family ipv4 unicast",
        f"neighbor {neighbor_ip} route-map {rm} in",
        "end",
        # Re-run inbound policy now instead of waiting for FRR's route-map timer.
        f"clear bgp ipv4 unicast {neighbor_ip} soft in",
    ]
    snap = snapshot_config(node)
    try:
        vtysh(node, *cmds)
    except VtyshError:
        restore_config(node, snap)
        raise
