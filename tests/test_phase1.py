"""Phase 1 acceptance tests. Needs root (Mininet):

    sudo .venv/bin/python -m pytest tests/test_phase1.py -v -s
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway.vtysh import (VtyshError, apply_local_pref, get_best_path,  # noqa: E402
                           restore_config, snapshot_config, vtysh)
from topo import two_router  # noqa: E402

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="Mininet needs root")

H2_LAN, H1_LAN = "10.0.2.0/24", "10.0.1.0/24"
R2_IP = "10.0.12.2"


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


@pytest.fixture(scope="module")
def net():
    n = two_router.start()
    # Converged = both routers hold the other's LAN as a best path.
    wait_for(lambda: get_best_path("r1", H2_LAN) and get_best_path("r2", H1_LAN),
             timeout=60, what="BGP convergence")
    yield n
    two_router.stop(n)


def test_vtysh_reaches_the_right_router(net):
    # Guards the classic bug: vtysh silently talking to another router or the host FRR.
    for name, asn in (("r1", 65001), ("r2", 65002)):
        assert f"hostname {name}" in vtysh(name, "show running-config")
        assert vtysh(name, "show bgp ipv4 unicast summary json", json_out=True)["as"] == asn


def test_a_h1_pings_h2(net):
    h1 = net["h1"]
    out = wait_for(lambda: (o := h1.cmd("ping -c1 -W1 10.0.2.10")) and " 0% packet loss" in o and o,
                   what="h1->h2 ping")
    print(out.strip().splitlines()[-2])


def test_b_get_best_path(net):
    bp1, bp2 = get_best_path("r1", H2_LAN), get_best_path("r2", H1_LAN)
    print(f"  r1 {H2_LAN}: {bp1}\n  r2 {H1_LAN}: {bp2}")
    assert bp1 == {"next_hop": R2_IP, "local_pref": 100, "as_path": "65002"}
    assert bp2 == {"next_hop": "10.0.12.1", "local_pref": 100, "as_path": "65001"}
    assert get_best_path("r1", "10.99.0.0/24") is None


def test_c_apply_local_pref_changes_rib(net):
    snap = snapshot_config("r1")
    try:
        apply_local_pref("r1", R2_IP, H2_LAN, 250)
        bp = wait_for(lambda: (b := get_best_path("r1", H2_LAN))["local_pref"] == 250 and b,
                      what="local-pref 250 in RIB")
        print(f"  after apply: {bp}")
        assert bp["next_hop"] == R2_IP  # route still accepted, only its local-pref changed
    finally:
        restore_config("r1", snap)


def test_c_apply_is_atomic_on_failure(net):
    before = snapshot_config("r1")
    # Unknown neighbor -> `neighbor ... route-map` fails after prefix-list/route-map
    # were already created; rollback must remove them.
    with pytest.raises(VtyshError) as e:
        apply_local_pref("r1", "10.9.9.9", H2_LAN, 250)
    print(f"  expected failure: {str(e.value).splitlines()[0]}")
    assert snapshot_config("r1") == before
    with pytest.raises(ValueError):
        apply_local_pref("r1", R2_IP, "10.0.2.1/24", 250)  # host bits set


def test_d_restore_returns_exact_state(net):
    snap, bp_before = snapshot_config("r1"), get_best_path("r1", H2_LAN)
    apply_local_pref("r1", R2_IP, H2_LAN, 300)
    wait_for(lambda: get_best_path("r1", H2_LAN)["local_pref"] == 300, what="local-pref 300")
    assert "RR-LP-IN-" in snapshot_config("r1")

    restore_config("r1", snap)
    wait_for(lambda: get_best_path("r1", H2_LAN) == bp_before, what="RIB back to original")
    assert snapshot_config("r1") == snap  # config text identical, line for line
    print(f"  restored: {get_best_path('r1', H2_LAN)}")


def test_d_restore_refuses_unparseable_snapshot(net):
    # frr-reload 8.1 wipes the whole config if the target file fails to parse;
    # restore_config must refuse instead of passing such a file through.
    before = snapshot_config("r1")
    with pytest.raises(VtyshError, match="refusing"):
        restore_config("r1", "Building configuration...\n" + before)
    assert snapshot_config("r1") == before
