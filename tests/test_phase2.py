"""Phase 2 acceptance tests (6-router topology). Needs root (Mininet):

    sudo -n .venv/bin/python -m pytest tests/test_phase2.py -v -s -p no:cacheprovider
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway.vtysh import (apply_local_pref, get_best_path, restore_config,  # noqa: E402
                           snapshot_config, vtysh)
from conftest import H2_LAN, N_PEERS, PRIMARY, all_established, established, wait_for  # noqa: E402
from topo import six_router as topo  # noqa: E402

BACKUP_300 = {"next_hop": "10.255.0.2", "local_pref": 300, "as_path": "65003 65004"}


def test_each_router_is_its_own_instance(six_net):
    for r, asn in topo.ASN.items():
        assert f"hostname {r}" in vtysh(r, "show running-config")
        assert vtysh(r, "show bgp ipv4 unicast summary json", json_out=True)["as"] == asn


def test_ospf_full_in_as65001(six_net):
    nb = vtysh("r3", "show ip ospf neighbor json", json_out=True)["neighbors"]
    states = {rid: e[0]["state"] for rid, e in nb.items()}
    print(f"  r3 OSPF neighbors: {states}")
    assert set(states) == {"10.255.0.1", "10.255.0.2"}
    assert all(s.startswith("Full") for s in states.values())
    # Loopbacks are reachable via OSPF: precondition for loopback-based iBGP.
    routes = vtysh("r3", "show ip route ospf json", json_out=True)
    assert {"10.255.0.1/32", "10.255.0.2/32"} <= set(routes)


def test_all_bgp_sessions_established(six_net):
    for r in N_PEERS:
        print(f"  {r}: {established(r)}")
    assert all_established()


def test_h1_pings_h2(six_net):
    out = wait_for(lambda: (o := six_net["h1"].cmd("ping -c3 -i0.2 -W1 10.0.2.10"))
                   and " 0% packet loss" in o and o, what="h1->h2 ping")
    print("  " + out.strip().splitlines()[-2])


def test_egress_prefers_primary(six_net):
    # Control plane: r3 (core) and r2 (backup edge) both pick the path via r1.
    for r in ("r3", "r2"):
        bp = get_best_path(r, H2_LAN)
        print(f"  {r} {H2_LAN}: {bp}")
        assert bp == PRIMARY
    # Data plane: the kernel actually forwards h1->h2 out r3-r1, then r1-r4.
    assert "dev r3-r1" in six_net["r3"].cmd("ip route get 10.0.2.10")
    assert "dev r1-r4" in six_net["r1"].cmd("ip route get 10.0.2.10")


def test_backup_lp_300_shifts_egress_and_rollback_restores(six_net):
    # Same knob the agent will use; also the Phase 3 "metric error" fault.
    snap, snap_r1 = snapshot_config("r2"), snapshot_config("r1")
    apply_local_pref("r2", "10.2.25.5", H2_LAN, 300)
    bp = wait_for(lambda: get_best_path("r3", H2_LAN) == BACKUP_300 and get_best_path("r3", H2_LAN),
                  what="r3 switches to backup")
    print(f"  after lp 300 on r2: r3 {bp}")
    cfg = snapshot_config("r2")
    # Entry inserted into the baseline map, baseline entry left untouched.
    assert "route-map ISP-B-IN permit 5" in cfg and "route-map ISP-B-IN permit 100" in cfg
    assert "RR-LP-IN-" not in cfg  # no replacement map was created
    assert wait_for(lambda: "dev r3-r2" in six_net["r3"].cmd("ip route get 10.0.2.10"),
                    what="r3 data plane via r2")
    assert " 0% packet loss" in six_net["h1"].cmd("ping -c3 -i0.2 -W1 10.0.2.10")

    restore_config("r2", snap)
    wait_for(lambda: get_best_path("r3", H2_LAN) == PRIMARY, what="r3 back to primary")
    assert snapshot_config("r2") == snap
    assert snapshot_config("r1") == snap_r1  # r1 never touched
    assert "dev r3-r1" in six_net["r3"].cmd("ip route get 10.0.2.10")
