"""Shared test helpers. Tests need root (Mininet):

    sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway.vtysh import get_best_path, vtysh  # noqa: E402

H2_LAN = "10.0.2.0/24"
PRIMARY = {"next_hop": "10.255.0.1", "local_pref": 200, "as_path": "65002 65004"}
# Expected BGP neighbor count per router in six_router: iBGP full mesh (2) + eBGP links.
N_PEERS = {"r1": 3, "r2": 3, "r3": 2, "r4": 2, "r5": 2, "r6": 2}


def wait_for(pred, timeout=30, interval=0.5, what="condition"):
    """Poll instead of sleeping a fixed time: fast when things are fast, bounded when not."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        result = pred()
        if result:
            print(f"  [{what}] ok after {time.monotonic() - t0:.1f}s")
            return result
        time.sleep(interval)
    raise AssertionError(f"timeout {timeout}s waiting for {what}")


def established(r):
    peers = vtysh(r, "show bgp ipv4 unicast summary json", json_out=True).get("peers", {})
    return {ip: p["state"] for ip, p in peers.items()}


def all_established():
    return all(len(s := established(r)) == n and set(s.values()) == {"Established"}
               for r, n in N_PEERS.items())


@pytest.fixture(scope="module")
def six_net():
    if os.geteuid() != 0:
        pytest.skip("Mininet needs root")
    from topo import six_router
    n = six_router.start()
    t0 = time.monotonic()
    wait_for(lambda: all_established() and get_best_path("r3", H2_LAN) == PRIMARY, timeout=90,
             what="OSPF + all BGP sessions + primary path at r3")
    print(f"  converged in {time.monotonic() - t0:.1f}s")
    yield n
    six_router.stop(n)
