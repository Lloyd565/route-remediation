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


def base_lps():
    """Offline stand-in for read_edge_lps: both edges at their baseline."""
    return {"r1": 200, "r2": 100}


# --- rule-checker (no root) ----------------------------------------------------

def test_rule_accepts_valid():
    assert Remediator(None, lps=base_lps, probe=ok_probe).rule_check(P) == (True, "ok")


def test_rule_non_edge():
    assert Remediator(None, lps=base_lps, probe=ok_probe).rule_check({**P, "router": "r3"}) == \
        (False, "router not an edge router")


def test_rule_prefix_scope():
    assert Remediator(None, lps=base_lps, probe=ok_probe).rule_check({**P, "prefix": "10.0.1.0/24"}) == \
        (False, "prefix out of scope")


@pytest.mark.parametrize("lp", [-1, 1001, "250", 250.0, True])
def test_rule_lp_range_and_type(lp):
    # LLM output arrives as JSON: a string/float/bool must be refused, not coerced.
    assert Remediator(None, lps=base_lps, probe=ok_probe).rule_check({**P, "local_pref": lp}) == \
        (False, "local_pref must be int in [0, 1000]")


def test_rule_target_link_down():
    assert Remediator(None, lps=base_lps, probe=down_probe).rule_check(P) == (False, "target link unhealthy: r2-r5")


def test_rule_revert_checks_primary_link():
    # lp 100 on r2 sends egress to r1, so it is r1-r4 that must be healthy.
    seen = []
    r = Remediator(None, lps=base_lps, probe=lambda net, intf: seen.append(intf) or down_probe(net, intf))
    assert r.rule_check({**P, "local_pref": 100}) == (False, "target link unhealthy: r1-r4")
    assert seen == ["r1-r4"]


def test_expected_exit_uses_live_lps():
    # After an agent revert raised r1 to 400, r2 needs MORE than 400 to take egress.
    live = {"r1": 400, "r2": 300}
    assert expected_exit({**P, "local_pref": 300}, live) == "r1"
    assert expected_exit({**P, "local_pref": 500}, live) == "r2"
    assert expected_exit({**P, "router": "r1", "local_pref": 300}, {"r1": 200, "r2": 300}) == "r1"  # tie
    assert expected_exit({**P, "local_pref": 50}, {"r1": None, "r2": 300}) == "r2"  # r1 has no path


def test_rule_checks_link_of_live_winner():
    # r1 at 400 (earlier revert): r2 lp 300 leaves egress on r1, so r1-r4 is checked.
    seen = []
    r = Remediator(None, lps=lambda: {"r1": 400, "r2": 100},
                   probe=lambda net, intf: seen.append(intf) or down_probe(net, intf))
    assert r.rule_check({**P, "local_pref": 300}) == (False, "target link unhealthy: r1-r4")
    assert seen == ["r1-r4"]


def test_rule_cooldown():
    times = iter([5.0, 11.0])
    r = Remediator(None, lps=base_lps, probe=ok_probe, clock=lambda: next(times))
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
    monkeypatch.setattr(remediate, "expected_exit", lambda p, lps=None: "r2")
    before = snapshot_config("r2")
    res = Remediator(six_net, verify_timeout=3).execute({**P, "local_pref": 150})
    print(f"  {res}")
    assert res["status"] == "rolled_back"
    assert snapshot_config("r2") == before
    assert nh() == "10.255.0.1"


# --- threshold loop (no root: injected observe + fake remediator) ---------------

from baselines.threshold import ThresholdLoop  # noqa: E402

PRI, BAK = "10.255.0.1", "10.255.0.2"


def sig(loss=0.0, up=True, nh=PRI):
    return {"loss_pct": loss, "link_up": up, "next_hop": nh}


class FakeRemediator:
    def __init__(self, *statuses):
        self.statuses, self.proposals = list(statuses), []

    def execute(self, p):
        self.proposals.append(p)
        return {"status": self.statuses.pop(0) if self.statuses else "applied", "reason": "fake",
                "t_apply": None, "t_verified": None}


def loop(*statuses):
    return ThresholdLoop(None, FakeRemediator(*statuses), observe=lambda: sig())


def test_decide_degrade_needs_n():
    lp = loop()
    assert lp.decide(sig(loss=20)) is None
    p = lp.decide(sig(loss=20))
    assert (p["router"], p["prefix"], p["local_pref"], p["reason"]) == ("r2", H2_LAN, 250, "degraded")


def test_decide_link_down_degrades():
    lp = loop()
    assert lp.decide(sig(loss=100, up=False, nh=BAK)) is None
    assert lp.decide(sig(loss=100, up=False, nh=BAK))["local_pref"] == 250


def test_decide_deadband_resets():
    lp = loop()
    assert [lp.decide(sig(loss=x)) for x in (20, 5, 20)] == [None, None, None]


def test_decide_recover_needs_m():
    lp = loop()
    lp.state = "DEGRADED"
    assert [lp.decide(sig(nh=BAK)) for _ in range(2)] == [None, None]
    p = lp.decide(sig(nh=BAK))
    assert (p["local_pref"], p["reason"]) == (100, "recovered")


@pytest.mark.parametrize("bad_nh", [BAK, None])  # None: no best path mid-convergence
def test_decide_misconfig(bad_nh):
    lp = loop()
    assert [lp.decide(sig(nh=bad_nh)) for _ in range(2)] == [None, None]
    p = lp.decide(sig(nh=bad_nh))
    assert (p["local_pref"], p["reason"]) == (100, "misconfig")


def test_decide_healthy_primary_is_quiet():
    lp = loop()
    assert all(lp.decide(sig()) is None for _ in range(5))


def test_step_transitions_only_when_applied():
    lp = ThresholdLoop(None, FakeRemediator("rolled_back", "error", "applied"),
                       observe=lambda: sig(loss=50))
    lp.step()                      # 1st bad cycle: no proposal yet
    lp.step()                      # proposal -> rolled_back
    assert lp.state == "NORMAL"
    lp.step()                      # still violated -> re-proposed -> error
    assert lp.state == "NORMAL"
    lp.step()                      # -> applied
    assert lp.state == "DEGRADED"
    assert [e["event"] for e in lp.events if e["event"] != "proposed"] == \
        ["detected", "rolled_back", "error", "applied"]


def test_step_probe_error():
    def boom():
        raise RuntimeError("unexpected fping output")
    lp = ThresholdLoop(None, FakeRemediator(), observe=boom)
    lp.step()
    assert lp.events[-1]["event"] == "probe_error" and lp.state == "NORMAL"


def test_run_stops():
    import threading
    import time
    lp = loop()
    lp.period_s = 2.0
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()
    t0 = time.monotonic()
    lp.run(stop)
    assert time.monotonic() - t0 < 2.5


# --- end-to-end: real loop vs. the three Phase 3 faults (root) -------------------

import contextlib  # noqa: E402
import threading  # noqa: E402

from conftest import wait_for  # noqa: E402
from faults import inject  # noqa: E402
from gateway.vtysh import vtysh  # noqa: E402


def reset_remediation():
    """Drop the seq 5 slot on r2. An earlier remediation leaves lp 100 there, which
    would mask (pre-fix) a metric error, so each fault test starts from baseline."""
    with contextlib.suppress(Exception):  # absent when nothing was remediated yet
        vtysh("r2", "configure terminal", "no route-map ISP-B-IN permit 5", "end")
    vtysh("r2", "clear bgp ipv4 unicast * soft in")
    wait_for(lambda: nh() == PRI, timeout=15, what="baseline primary path")


@contextlib.contextmanager
def running_loop(net):
    reset_remediation()
    lp = ThresholdLoop(net, Remediator(net))
    stop = threading.Event()
    t = threading.Thread(target=lp.run, args=(stop,), daemon=True)
    t.start()
    try:
        yield lp
    finally:
        stop.set()
        t.join(10)
        for e in lp.events:
            print(f"    {e['event']:<12} {e['state']:<9} {e.get('reason', '')} {e.get('signals', '')}")


def mttr(lp):
    """Seconds from first 'detected' to the 'applied' that closed it."""
    det = next(e["t"] for e in lp.events if e["event"] == "detected")
    app = next(e["t_verified"] for e in lp.events if e["event"] == "applied" and e["t"] >= det)
    return app - det


def test_net_loss_ramp_failover_and_revert(six_net):
    stop_ramp = threading.Event()
    with running_loop(six_net) as lp:
        ramp = threading.Thread(target=inject.loss_ramp, args=(six_net,),
                                kwargs={"hold_s": 6, "stop": stop_ramp}, daemon=True)
        ramp.start()
        try:
            wait_for(lambda: lp.state == "DEGRADED" and nh() == BAK, timeout=60, what="failover")
            print(f"  detect->verified failover: {mttr(lp):.1f}s")
        finally:
            stop_ramp.set()
            ramp.join(10)
            inject.clear_loss(six_net, "r1-r4")
        wait_for(lambda: lp.state == "NORMAL" and nh() == PRI, timeout=60, what="revert")


def test_net_metric_error_fixed(six_net):
    with running_loop(six_net) as lp:
        try:
            inject.metric_error(six_net)
            wait_for(lambda: any(e["event"] == "applied" and e["proposal_reason"] == "misconfig"
                                 for e in lp.events) and nh() == PRI, timeout=40, what="misconfig fix")
            print(f"  detect->verified fix: {mttr(lp):.1f}s")
            # Fixed by overriding, not by touching the operator's faulty entry.
            assert "set local-preference 300" in vtysh("r2", "show running-config")
        finally:
            inject.clear_metric_error(six_net)


def test_net_link_flap_no_oscillation(six_net):
    with running_loop(six_net) as lp:
        inject.link_flap(six_net, count=3)  # blocking, ~39s
        wait_for(lambda: lp.state == "NORMAL" and nh() == PRI, timeout=60, what="end on primary")
        applied = sum(e["event"] == "applied" for e in lp.events)
        print(f"  applied changes: {applied}")
        assert applied <= 2


# --- review fixes: execute never raises, never leaves an unverified change ---------

from gateway.vtysh import VtyshError  # noqa: E402


def boom(*a, **k):
    raise RuntimeError("unexpected fping output")


@pytest.fixture
def fake_frr(monkeypatch):
    """Stub every FRR touch point of execute; record restore calls."""
    calls = {"restore": 0}
    monkeypatch.setattr(remediate, "link_ends", lambda net, intf: (None, "10.2.25.5"))
    monkeypatch.setattr(remediate, "snapshot_config", lambda r: "SNAP")
    monkeypatch.setattr(remediate, "apply_local_pref", lambda *a: None)
    monkeypatch.setattr(remediate, "vtysh", lambda *a, **k: "")

    def restore(r, snap):
        assert snap == "SNAP"
        calls["restore"] += 1
    monkeypatch.setattr(remediate, "restore_config", restore)
    return calls


def test_execute_probe_error_fails_closed():
    res = Remediator(None, lps=base_lps, probe=boom).execute(P)
    assert res["status"] == "rejected" and res["reason"].startswith("rule_check error")


def test_execute_verify_exception_rolls_back(fake_frr, monkeypatch):
    monkeypatch.setattr(remediate, "get_best_path", boom)  # e.g. empty JSON mid-reload
    res = Remediator(None, lps=base_lps, probe=ok_probe, verify_timeout=0.3).execute(P)
    assert res["status"] == "rolled_back" and fake_frr["restore"] == 1


def test_execute_apply_exception_rolls_back(fake_frr, monkeypatch):
    monkeypatch.setattr(remediate, "apply_local_pref", boom)
    res = Remediator(None, lps=base_lps, probe=ok_probe).execute(P)
    assert res["status"] == "rolled_back" and fake_frr["restore"] == 1


def test_execute_restore_failure_is_distinct(fake_frr, monkeypatch):
    monkeypatch.setattr(remediate, "get_best_path", lambda *a: None)
    monkeypatch.setattr(remediate, "restore_config", boom)
    res = Remediator(None, lps=base_lps, probe=ok_probe, verify_timeout=0.3).execute(P)
    assert res["status"] == "rollback_failed"


def test_execute_soft_clear_failure_still_rolled_back(fake_frr, monkeypatch):
    monkeypatch.setattr(remediate, "get_best_path", lambda *a: None)

    def vt(*a, **k):
        raise VtyshError("clear failed")
    monkeypatch.setattr(remediate, "vtysh", vt)
    res = Remediator(None, lps=base_lps, probe=ok_probe, verify_timeout=0.3).execute(P)
    assert res["status"] == "rolled_back" and fake_frr["restore"] == 1


def test_step_survives_execute_exception():
    class Exploding:
        def execute(self, p):
            raise RuntimeError("bug")
    lp = ThresholdLoop(None, Exploding(), observe=lambda: sig(loss=50))
    lp.step()
    lp.step()
    assert lp.events[-1]["event"] == "error" and lp.state == "NORMAL"
