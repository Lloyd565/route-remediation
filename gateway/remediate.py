"""Shared remediation pipeline: rule_check -> snapshot -> apply -> verify -> rollback.

Both the threshold baseline (Phase 4) and the LLM agent (Phase 5) hand a *proposal*
to Remediator.execute. Keeping one pipeline means the comparison measures only who
proposes, never differences in safety checks or apply mechanics.

Proposal: {"router": str, "prefix": str, "local_pref": int, "reason": str}. It mirrors
the agent tool apply_local_preference(router_id, prefix, preference_val); the eBGP
neighbor is derived from the router (each edge router has exactly one WAN peer).
"""
import contextlib
import time

from gateway.vtysh import (DEFAULT_LOCAL_PREF, apply_local_pref, get_best_path,
                           restore_config, snapshot_config, vtysh)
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


def read_edge_lps():
    """{edge: effective local-pref of its own eBGP path to H2_LAN, or None if it has none}.

    Read from the BGP table, after inbound policy: this sees the agent's seq 5 on EITHER
    edge and a faulty baseline entry alike. The edge keeps its eBGP path (with locPrf)
    even when the other edge's iBGP path is best.
    """
    lps = {}
    for r in EDGES:
        paths = vtysh(r, f"show bgp ipv4 unicast {H2_LAN} json", json_out=True).get("paths", [])
        ext = [x for x in paths if x.get("peer", {}).get("type") == "external"]
        lps[r] = ext[0].get("locPrf", DEFAULT_LOCAL_PREF) if ext else None
    return lps


def expected_exit(p, lps=None):
    """Edge router that wins egress after `p` is applied, given the edges' current
    local-prefs `lps` (default: baseline). Ties -> r1, the primary: equal lp falls
    through to lower router-id. An edge without a path (None) cannot win."""
    lps = dict(lps or {r: lp for r, (_, lp) in EDGES.items()})
    lps[p["router"]] = p["local_pref"]
    return max(sorted(lps), key=lambda r: -1 if lps[r] is None else lps[r])  # sorted -> r1 wins ties


class Remediator:
    def __init__(self, net, probe=get_link_packet_loss, clock=time.monotonic,
                 verify_timeout=VERIFY_TIMEOUT_S, lps=read_edge_lps):
        self.net, self.probe, self.clock, self.lps = net, probe, clock, lps
        self._exit = None  # rule_check's prediction, reused by verify
        self.verify_timeout = verify_timeout
        self._last_applied = None
        self.last_result = None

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
        # Predict from LIVE local-prefs: the agent may have raised r1 in an earlier
        # episode, so assuming baselines would mispredict (and roll back) a failover.
        self._exit = expected_exit(p, self.lps())
        intf = wan_intf(self._exit)
        s = self.probe(self.net, intf)
        if not s["link_up"] or s["loss_pct"] >= LOSS_HIGH:
            return False, f"target link unhealthy: {intf}"
        if self._last_applied is not None and self.clock() - self._last_applied < COOLDOWN_S:
            return False, "cooldown"
        return True, "ok"

    def execute(self, p):
        # Kept for callers that only see a summary (the agent's tool returns
        # status/reason to the model; AgentLoop still needs the timestamps for MTTR).
        self.last_result = self._execute(p)
        return self.last_result

    def _execute(self, p):
        """Run one proposal through the whole pipeline. Never raises: the caller is a
        loop that must keep running, so every failure becomes a status:
          rejected        rule_check said no, or could not prove the target link healthy
          error           failed before anything was applied (nothing changed)
          applied         applied and verified
          rolled_back     apply or verify failed, snapshot restored
          rollback_failed restore itself failed: config on `router` may be dirty
        """
        res = {"status": "rejected", "reason": "", "t_apply": None, "t_verified": None,
               "exit": None}
        try:
            ok, res["reason"] = self.rule_check(p)
        except Exception as e:  # probe failed: link health unproven -> fail closed
            res["reason"] = f"rule_check error: {e}"[-300:]
            return res
        if not ok:
            return res
        router = p["router"]
        res["exit"] = self._exit
        want = loopback(self._exit)
        try:
            nbr = link_ends(self.net, wan_intf(router))[1]
            snap = snapshot_config(router)
        except Exception as e:
            res.update(status="error", reason=f"pre-apply: {e}"[-300:])
            return res
        res["t_apply"] = time.time()
        # From here on the router may have changed: ANY failure must restore `snap`,
        # never leave an unverified change live.
        try:
            apply_local_pref(router, nbr, p["prefix"], p["local_pref"])
            if self._wait_nh(want):
                res.update(status="applied", reason="verified", t_verified=time.time())
                self._last_applied = self.clock()
                return res
            why = f"verify failed: next hop != {want}"
        except Exception as e:
            why = f"apply error: {e}"
        try:
            restore_config(router, snap)
        except Exception as e:
            res.update(status="rollback_failed", reason=f"{why}; restore: {e}"[-300:])
            return res
        # restore_config alone waits on FRR's route-map timer (~5-6s back to the old
        # path); re-running inbound policy now keeps rollback MTTR short. Best effort:
        # the restore already succeeded and the timer converges anyway.
        with contextlib.suppress(Exception):
            vtysh(router, f"clear bgp ipv4 unicast {nbr} soft in")
        res.update(status="rolled_back", reason=why[-300:])
        return res

    def _wait_nh(self, want):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.verify_timeout:
            try:
                if (get_best_path("r3", H2_LAN) or {}).get("next_hop") == want:
                    return True
            except Exception:  # e.g. empty JSON mid-convergence: just "not yet"
                pass
            time.sleep(0.2)
        return False
