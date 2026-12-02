"""Phase 4: shared remediation pipeline + threshold closed loop.

Rule/loop unit tests run without root (fake probe/clock/observe):
    .venv/bin/python -m pytest tests/test_phase4.py -v -k "not net"
`test_net_*` need root (Mininet):
    sudo -n .venv/bin/python -m pytest tests/test_phase4.py -v -s -p no:cacheprovider
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from conftest import H2_LAN  # noqa: E402
from gateway import remediate  # noqa: E402
from gateway.remediate import Remediator, expected_exit  # noqa: E402
from gateway.vtysh import get_best_path, snapshot_config  # noqa: E402


def ok_probe(net, intf):
    return {"link_up": True, "loss_pct": 0.0}


def down_probe(net, intf):
    return {"link_up": False, "loss_pct": 100.0}


P = {"router": "r2", "prefix": H2_LAN, "local_pref": 250, "reason": "t"}


# --- rule-checker (no root) ----------------------------------------------------

def test_rule_accepts_valid():
    assert Remediator(None, probe=ok_probe).rule_check(P) == (True, "ok")


def test_rule_non_edge():
    assert Remediator(None, probe=ok_probe).rule_check({**P, "router": "r3"}) == \
        (False, "router not an edge router")


def test_rule_prefix_scope():
    assert Remediator(None, probe=ok_probe).rule_check({**P, "prefix": "10.0.1.0/24"}) == \
        (False, "prefix out of scope")


@pytest.mark.parametrize("lp", [-1, 1001, "250", 250.0, True])
def test_rule_lp_range_and_type(lp):
    # LLM output arrives as JSON: a string/float/bool must be refused, not coerced.
    assert Remediator(None, probe=ok_probe).rule_check({**P, "local_pref": lp}) == \
        (False, "local_pref must be int in [0, 1000]")


def test_rule_target_link_down():
    assert Remediator(None, probe=down_probe).rule_check(P) == (False, "target link unhealthy: r2-r5")


def test_rule_revert_checks_primary_link():
    # lp 100 on r2 sends egress to r1, so it is r1-r4 that must be healthy.
    seen = []
    r = Remediator(None, probe=lambda net, intf: seen.append(intf) or down_probe(net, intf))
    assert r.rule_check({**P, "local_pref": 100}) == (False, "target link unhealthy: r1-r4")
    assert seen == ["r1-r4"]


def test_rule_cooldown():
    times = iter([5.0, 11.0])
    r = Remediator(None, probe=ok_probe, clock=lambda: next(times))
    r._last_applied = 0.0
    assert r.rule_check(P) == (False, "cooldown")
    assert r.rule_check(P) == (True, "ok")


def test_expected_exit():
    assert expected_exit(P) == "r2"
    assert expected_exit({**P, "local_pref": 100}) == "r1"
    assert expected_exit({**P, "local_pref": 200}) == "r1"  # tie -> primary


# --- executor (root) -----------------------------------------------------------

def nh():
    return (get_best_path("r3", H2_LAN) or {}).get("next_hop")


def test_net_execute_failover_and_back(six_net):
    res = Remediator(six_net).execute(P)
    print(f"  {res}")
    assert res["status"] == "applied" and nh() == "10.255.0.2"
    # Fresh Remediator: same pipeline, without the first change's cooldown.
    res = Remediator(six_net).execute({**P, "local_pref": 100})
    print(f"  {res}")
    assert res["status"] == "applied" and nh() == "10.255.0.1"


def test_net_forced_rollback(six_net, monkeypatch):
    # lp 150 keeps egress on r1, but we claim it should move to r2: verify must
    # fail, and the pipeline must leave r2's config exactly as it found it.
    monkeypatch.setattr(remediate, "expected_exit", lambda p: "r2")
    before = snapshot_config("r2")
    res = Remediator(six_net, verify_timeout=3).execute({**P, "local_pref": 150})
    print(f"  {res}")
    assert res["status"] == "rolled_back"
    assert snapshot_config("r2") == before
    assert nh() == "10.255.0.1"
