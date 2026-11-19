"""Phase 3 acceptance tests: telemetry + the three faults. Needs root (Mininet):

    sudo -n .venv/bin/python -m pytest tests/test_phase3.py -v -s -p no:cacheprovider
"""
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from conftest import H2_LAN, PRIMARY, all_established, wait_for  # noqa: E402
from faults import inject  # noqa: E402
from gateway.vtysh import get_best_path, snapshot_config  # noqa: E402
from telemetry.probe import get_link_packet_loss, netexec  # noqa: E402

BACKUP_300 = {"next_hop": "10.255.0.2", "local_pref": 300, "as_path": "65003 65004"}
BACKUP_100 = {"next_hop": "10.255.0.2", "local_pref": 100, "as_path": "65003 65004"}


def configured_loss(net, intf):
    m = re.search(r"loss (\d+)%", netexec(net[intf.split("-")[0]], f"tc qdisc show dev {intf}"))
    return int(m[1]) if m else None


def test_telemetry_baseline(six_net):
    r = get_link_packet_loss(six_net, "r1-r4")
    print(f"  {r}")
    assert r["link_up"] and r["loss_pct"] == 0 and r["qdisc_dropped"] == 0


def test_telemetry_sees_netem_loss_that_iface_counters_miss(six_net):
    inject.set_loss(six_net, "r1-r4", 20)
    try:
        r = get_link_packet_loss(six_net, "r1-r4", count=200)
        print(f"  netem 20%: {r}")
        assert 10 <= r["loss_pct"] <= 30  # 200 probes: ~3.5 sigma band around 20%
        assert r["qdisc_dropped"] > 0
        # The design premise: kernel interface counters do not see netem drops.
        stats = {k: int(netexec(six_net["r1"], f"cat /sys/class/net/r1-r4/statistics/{k}"))
                 for k in ("tx_errors", "tx_dropped")}
        print(f"  interface counters: {stats}")
        assert stats == {"tx_errors": 0, "tx_dropped": 0}
    finally:
        inject.clear_loss(six_net, "r1-r4")
    assert configured_loss(six_net, "r1-r4") is None


def test_fault_loss_ramp(six_net):
    steps, stop = (5, 20, 40), threading.Event()
    th = threading.Thread(target=inject.loss_ramp, args=(six_net, "r1-r4"),
                          kwargs=dict(steps=steps, hold_s=2.5, stop=stop))
    seen = []
    try:
        th.start()
        while th.is_alive():
            # Telemetry runs concurrently with the fault thread (netexec, not node.cmd).
            cfg = configured_loss(six_net, "r1-r4")
            r = get_link_packet_loss(six_net, "r1-r4", count=100)
            print(f"  configured {cfg}% -> measured {r['loss_pct']}%")
            if cfg is not None and cfg not in seen:
                seen.append(cfg)
    finally:
        stop.set()
        th.join()
    assert seen == list(steps)
    assert configured_loss(six_net, "r1-r4") == steps[-1]  # degraded link stays degraded
    inject.clear_loss(six_net, "r1-r4")
    assert configured_loss(six_net, "r1-r4") is None


def test_fault_metric_error(six_net):
    snap = snapshot_config("r2")
    inject.metric_error(six_net)
    try:
        bp = wait_for(lambda: get_best_path("r3", H2_LAN) == BACKUP_300 and get_best_path("r3", H2_LAN),
                      what="egress moved to backup")
        print(f"  r3 with metric error: {bp}")
        # Every link is healthy: only the control plane is wrong. Loss-based
        # detection alone cannot catch this fault.
        assert get_link_packet_loss(six_net, "r1-r4")["loss_pct"] == 0
    finally:
        inject.clear_metric_error(six_net)
    wait_for(lambda: get_best_path("r3", H2_LAN) == PRIMARY, what="back to primary")
    assert snapshot_config("r2") == snap


def test_fault_link_flap(six_net):
    stop = threading.Event()
    th = threading.Thread(target=inject.link_flap, args=(six_net, "r1-r4"),
                          kwargs=dict(count=1, down_s=6, up_s=0, stop=stop))
    try:
        th.start()
        wait_for(lambda: not get_link_packet_loss(six_net, "r1-r4", count=5)["link_up"],
                 timeout=5, what="r1-r4 down")
        bp = wait_for(lambda: get_best_path("r3", H2_LAN) == BACKUP_100 and get_best_path("r3", H2_LAN),
                      timeout=10, what="failover to backup")
        print(f"  r3 while primary down: {bp}")
        th.join()
        t_up = time.monotonic()
        wait_for(lambda: all_established() and get_best_path("r3", H2_LAN) == PRIMARY,
                 timeout=150, what="primary restored after link up")
        print(f"  recovery after link up: {time.monotonic() - t_up:.1f}s")
    finally:
        stop.set()
        th.join()
        inject.clear_flap(six_net, "r1-r4")
