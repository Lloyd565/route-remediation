"""AgentLoop: Phase 4 threshold detection, LLM decision.

Same observe/decide/state machine as ThresholdLoop (so detection is identical in the
Phase 7 comparison); only act() differs: the detected violation goes to the agent,
which proposes and applies through the shared Remediator via its tools.
"""
import time

from baselines.threshold import PERIOD_S, ThresholdLoop

# After an episode that changed nothing, don't ask again for this long even if the
# violation persists: the loop cycles every 2s and the free tier allows 1K requests/day.
AGENT_RETRY_S = 30.0


class AgentLoop(ThresholdLoop):
    def __init__(self, net, remediator, agent, observe=None, period_s=PERIOD_S,
                 clock=time.monotonic):
        super().__init__(net, remediator, observe=observe, period_s=period_s)
        self.agent, self.clock = agent, clock
        self.episodes = []  # full results incl. transcripts (too big for events)
        self._next_call = None

    def act(self, p, s):
        if self._next_call is not None and self.clock() < self._next_call:
            return []
        try:
            ep = self.agent.handle({"kind": p["reason"], "signals": s, "state": self.state})
        except Exception as e:  # an agent bug must not kill the loop thread
            ep = {"mode": getattr(self.agent, "mode", None), "applied": None,
                  "last_status": "error", "error": f"{type(e).__name__}: {e}"[:300], "steps": 0,
                  "requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "latency_s": 0.0,
                  "transcript": []}
        self.episodes.append(ep)
        self._log("agent", **{k: v for k, v in ep.items() if k not in ("transcript", "applied")},
                  applied=ep["applied"])
        if not ep["applied"]:
            self._next_call = self.clock() + AGENT_RETRY_S
            return [(None, {"status": ep["last_status"], "reason": "agent episode",
                            "t_apply": None, "t_verified": None})]
        self._next_call = None
        last = getattr(self.remediator, "last_result", None) or {}
        # "exit" is the verified egress: the state must follow it, not a baseline guess
        # (e.g. r1 lp 200 while r2 sits at 300 changes nothing: egress stays on r2).
        return [(ep["applied"], {"status": "applied", "reason": "agent",
                                 "t_apply": last.get("t_apply"), "t_verified": last.get("t_verified"),
                                 "exit": last.get("exit")})]
