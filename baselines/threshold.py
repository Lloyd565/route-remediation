"""Phase 4 non-AI baseline: threshold rules -> proposal -> shared Remediator.

A synchronous polling loop with two states:
  NORMAL   --primary degraded N_DEGRADE cycles-->        lp 250 on r2 --> DEGRADED
  NORMAL   --primary healthy, but egress not on it------> lp 100 on r2 (misconfig fix)
  DEGRADED --primary healthy M_RECOVER cycles----------> lp 100 on r2 --> NORMAL
Only an *applied* (verified) change moves the state; a rejected or rolled-back
proposal leaves the violation in place, so it is re-proposed next cycle.
"""
import threading
import time

from gateway.remediate import H2_LAN, LOSS_HIGH, LOSS_LOW, PRIMARY_NH, expected_exit
from gateway.vtysh import get_best_path
from telemetry.probe import get_link_packet_loss

PRIMARY_INTF = "r1-r4"
PERIOD_S = 2.0
N_DEGRADE = 2      # consecutive bad cycles before failing over (one noisy probe is not enough)
# 3, not 2: after a link comes back BGP needs ~2s to return to the primary; 2 cycles
# (~4s incl. probe time) could read that window as a misconfig on every link flap.
N_MISCONFIG = 3
M_RECOVER = 3      # consecutive healthy cycles before reverting (anti-oscillation)
LP_FAILOVER = 250  # above the primary's 200 -> backup wins
LP_NORMAL = 100    # below 200 -> primary wins; also overrides a faulty seq 100 on r2


class ThresholdLoop:
    def __init__(self, net, remediator, observe=None, period_s=PERIOD_S):
        self.net, self.remediator, self.period_s = net, remediator, period_s
        self.observe = observe or self._observe
        self.state = "NORMAL"
        self.events = []
        self._bad = self._good = self._mis = 0
        self._open = False  # a violation was detected and not yet fixed (MTTR window)

    def _observe(self):
        s = get_link_packet_loss(self.net, PRIMARY_INTF)
        return {"loss_pct": s["loss_pct"], "link_up": s["link_up"],
                "next_hop": (get_best_path("r3", H2_LAN) or {}).get("next_hop")}

    def _log(self, event, **kw):
        self.events.append({"t": time.time(), "event": event, "state": self.state, **kw})

    def decide(self, s):
        """Update counters from one observation; return a proposal or None."""
        degraded = not s["link_up"] or s["loss_pct"] >= LOSS_HIGH
        healthy = s["link_up"] and s["loss_pct"] <= LOSS_LOW
        if not (degraded or healthy):  # dead band (2, 10): too noisy to act either way
            self._bad = self._good = self._mis = 0
            return None
        if self.state == "DEGRADED":
            self._good = self._good + 1 if healthy else 0
            return self._proposal(LP_NORMAL, "recovered") if self._good >= M_RECOVER else None
        self._bad = self._bad + 1 if degraded else 0
        if self._bad >= N_DEGRADE:
            return self._proposal(LP_FAILOVER, "degraded")
        # Misconfig is judged only while the primary is healthy: during an outage,
        # egress on the backup is correct, not a violation.
        self._mis = self._mis + 1 if healthy and s["next_hop"] != PRIMARY_NH else 0
        return self._proposal(LP_NORMAL, "misconfig") if self._mis >= N_MISCONFIG else None

    @staticmethod
    def _proposal(lp, reason):
        return {"router": "r2", "prefix": H2_LAN, "local_pref": lp, "reason": reason}

    def step(self):
        try:
            s = self.observe()
        except Exception as e:  # a failed probe must not kill the loop
            self._log("probe_error", error=str(e)[-300:])
            return
        p = self.decide(s)
        if p is None:
            return
        if not self._open:
            self._open = True
            self._log("detected", signals=s, reason=p["reason"])
        for prop, res in self.act(p, s):
            applied = res["status"] == "applied"
            # The verified exit when the pipeline reports it; test fakes don't.
            exit_ = (res.get("exit") or expected_exit(prop)) if applied else None
            # proposal + exit let the experiment runner tell a change that moved
            # traffic from one that landed where BGP had already moved it.
            self._log(res["status"], reason=res["reason"], proposal_reason=p["reason"],
                      t_apply=res["t_apply"], t_verified=res["t_verified"],
                      proposal=prop, exit=exit_)
            if applied:
                # State follows the change's effect, not its label: an agent's
                # proposal carries no "degraded"/"recovered" meaning.
                self.state = "DEGRADED" if exit_ == "r2" else "NORMAL"
                self._bad = self._good = self._mis = 0
                self._open = False

    def act(self, p, s):
        """Turn a detected violation into [(proposal, execute result)]. The baseline
        applies its fixed proposal; AgentLoop overrides this to ask the LLM."""
        self._log("proposed", proposal=p)
        try:
            res = self.remediator.execute(p)
        except Exception as e:  # execute promises not to raise; a bug must not kill the loop
            res = {"status": "error", "reason": f"execute raised: {e}"[-300:],
                   "t_apply": None, "t_verified": None}
        return [(p, res)]

    def run(self, stop: threading.Event):
        while not stop.is_set():
            t0 = time.monotonic()
            self.step()
            stop.wait(max(0.0, self.period_s - (time.monotonic() - t0)))
