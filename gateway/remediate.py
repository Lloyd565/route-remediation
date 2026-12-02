"""Shared remediation pipeline: rule_check -> snapshot -> apply -> verify -> rollback.

Both the threshold baseline (Phase 4) and the LLM agent (Phase 5) hand a *proposal*
to Remediator.execute. Keeping one pipeline means the comparison measures only who
proposes, never differences in safety checks or apply mechanics.

Proposal: {"router": str, "prefix": str, "local_pref": int, "reason": str}. It mirrors
the agent tool apply_local_preference(router_id, prefix, preference_val); the eBGP
neighbor is derived from the router (each edge router has exactly one WAN peer).
"""
import time

from gateway.vtysh import (VtyshError, apply_local_pref, get_best_path, restore_config,
                           snapshot_config, vtysh)
from telemetry.probe import get_link_packet_loss, link_ends
from topo.six_router import WAN_POLICY

H2_LAN = "10.0.2.0/24"        # scope: egress h1 -> h2 only
PRIMARY_NH = "10.255.0.1"     # r1 loopback, as seen in r3's best path
LOSS_HIGH = 10.0              # % loss at which a link counts as degraded
LOSS_LOW = 2.0                # % loss at or below which a link counts as healthy
LP_RANGE = (0, 1000)
COOLDOWN_S = 10.0             # min gap between applied changes (anti-oscillation)
VERIFY_TIMEOUT_S = 8.0        # apply converges <1s; slack for loaded hosts

# Edge router -> (WAN interface, baseline local-pref), derived from the topology so
# a topology change cannot silently desync the rule-checker.
EDGES = {r: (f"{r}-{peer}", lp) for (r, peer), (_, lp) in WAN_POLICY.items()}


def wan_intf(router):
    return EDGES[router][0]


def loopback(router):
    return f"10.255.0.{router[1:]}"


def expected_exit(p):
    """Edge router that wins egress after `p` is applied (ties -> r1, the primary:
    equal lp falls through to lower router-id)."""
    # ponytail: assumes the other edge is at its baseline lp. True while only r2's
    # seq 5 is ever touched; read the live lp if the agent starts changing both edges.
    lps = {r: lp for r, (_, lp) in EDGES.items()}
    lps[p["router"]] = p["local_pref"]
    return max(sorted(lps), key=lambda r: lps[r])  # sorted -> r1 wins ties


class Remediator:
    def __init__(self, net, probe=get_link_packet_loss, clock=time.monotonic,
                 verify_timeout=VERIFY_TIMEOUT_S):
        self.net, self.probe, self.clock = net, probe, clock
        self.verify_timeout = verify_timeout
        self._last_applied = None

    def rule_check(self, p):
        """(ok, reason). Order matters: cheap static checks before probing a link."""
        if p.get("router") not in EDGES:
            return False, "router not an edge router"
        if p.get("prefix") != H2_LAN:
            return False, "prefix out of scope"
        lp = p.get("local_pref")
        # type() not isinstance(): bool is an int subclass, and LLM JSON may carry
        # "250" or 250.0 that we refuse rather than guess at.
        if type(lp) is not int or not LP_RANGE[0] <= lp <= LP_RANGE[1]:
            return False, "local_pref must be int in [0, 1000]"
        # Never steer egress onto a broken link (e.g. failing over to a dead backup).
        intf = wan_intf(expected_exit(p))
        s = self.probe(self.net, intf)
        if not s["link_up"] or s["loss_pct"] >= LOSS_HIGH:
            return False, f"target link unhealthy: {intf}"
        if self._last_applied is not None and self.clock() - self._last_applied < COOLDOWN_S:
            return False, "cooldown"
        return True, "ok"

    def execute(self, p):
        """Run one proposal through the whole pipeline. Never raises on network/FRR
        failure: the caller (a loop) must keep running and log the status."""
        res = {"status": "rejected", "reason": "", "t_apply": None, "t_verified": None}
        ok, res["reason"] = self.rule_check(p)
        if not ok:
            return res
        router = p["router"]
        nbr = link_ends(self.net, wan_intf(router))[1]
        want = loopback(expected_exit(p))
        try:
            snap = snapshot_config(router)
            res["t_apply"] = time.time()
            apply_local_pref(router, nbr, p["prefix"], p["local_pref"])
            if self._wait_nh(want):
                res.update(status="applied", reason="verified", t_verified=time.time())
                self._last_applied = self.clock()
                return res
            restore_config(router, snap)
            # restore_config alone waits on FRR's route-map timer (~5-6s back to the
            # old path); re-running inbound policy now keeps rollback MTTR short.
            vtysh(router, f"clear bgp ipv4 unicast {nbr} soft in")
            res.update(status="rolled_back", reason=f"verify failed: next hop != {want}")
        except VtyshError as e:
            res.update(status="error", reason=str(e)[-300:])
        return res

    def _wait_nh(self, want):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.verify_timeout:
            if (get_best_path("r3", H2_LAN) or {}).get("next_hop") == want:
                return True
            time.sleep(0.2)
        return False
