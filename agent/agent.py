"""One remediation episode: anomaly in, at most one verified local-pref change out.

zeroshot: code gathers context (r3's best path), the model must answer with one
          apply_local_preference call. Exactly one request.
react:    the model gathers what it wants with the 3 tools, ≤ max_steps requests.
          A rejected/rolled-back apply goes back to the model, which may try again.
Every request's tokens are counted, so Phase 7 can compare cost per mode.
"""
import json
import time

from agent.llm import LLMError
from agent.tools import APPLY_ONLY, TOOLS
from gateway.remediate import H2_LAN

# Facts and constraints only. The concrete local-pref values are deliberately NOT
# given: choosing them is the decision being evaluated against the baseline.
SYSTEM_PROMPT = f"""You are a network remediation agent for AS65001.
Intent: egress traffic to {H2_LAN} leaves via the primary edge r1 (ISP-A, WAN interface r1-r4,
baseline local-preference 200). It may use the backup edge r2 (ISP-B, WAN interface r2-r5,
baseline local-preference 100) only while the primary is degraded (link down or high packet loss).
When the primary is healthy again, egress must return to it.
r3 is the core router in front of the source host; its best path shows the current egress
(next hop 10.255.0.1 = r1, 10.255.0.2 = r2). Higher local-preference wins.
Your only action is apply_local_preference. A rule-checker enforces: router must be r1 or r2,
prefix must be {H2_LAN}, preference_val must be an integer 0..1000, the link that would carry
egress after the change must be healthy, and changes are rate-limited (cooldown).
Make exactly one change that restores the intent for the reported anomaly."""


class Agent:
    def __init__(self, llm, toolbox, mode="react", max_steps=5):
        if mode not in ("react", "zeroshot"):
            raise ValueError(f"unknown mode {mode!r}")
        self.llm, self.toolbox, self.mode, self.max_steps = llm, toolbox, mode, max_steps

    def _user_message(self, anomaly):
        msg = f"Anomaly detected by the monitoring loop:\n{json.dumps(anomaly)}"
        if self.mode == "zeroshot":
            ctx = self.toolbox.call("query_bgp_routes", json.dumps({"router_id": "r3"}))
            msg += f"\nCurrent best path at r3:\n{json.dumps(ctx)}"
        return msg

    def handle(self, anomaly):
        t0 = time.monotonic()
        zs = self.mode == "zeroshot"
        tools, choice = (APPLY_ONLY, "required") if zs else (TOOLS, "auto")
        msgs = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": self._user_message(anomaly)}]
        out = {"mode": self.mode, "applied": None, "last_status": "no_action", "steps": 0,
               "requests": 0, "prompt_tokens": 0, "completion_tokens": 0}
        for _ in range(1 if zs else self.max_steps):
            try:
                msg, usage = self.llm.chat(msgs, tools, choice)
            except LLMError as e:
                # Keep the (already redacted) reason: 401 bad key, 400 tool_use_failed and
                # "gave up after 429s" need different fixes.
                out["last_status"], out["error"] = "llm_error", str(e)
                break
            out["requests"] += 1
            out["prompt_tokens"] += usage["prompt_tokens"]
            out["completion_tokens"] += usage["completion_tokens"]
            msgs.append(msg)
            calls = msg.get("tool_calls") or []
            if not calls:
                break
            for c in calls:
                # Every tool call needs a tool message with its id, or the next request
                # is invalid; after a verified change the rest are refused, not run.
                if out["applied"]:
                    result = {"error": "episode finished"}
                else:
                    out["steps"] += 1
                    name, args = c["function"]["name"], c["function"]["arguments"]
                    result = self.toolbox.call(name, args)
                    if name == "apply_local_preference":
                        out["last_status"] = result.get("status", "error")
                        if out["last_status"] == "applied":
                            a = json.loads(args)
                            out["applied"] = {"router": a["router_id"], "prefix": a["prefix"],
                                              "local_pref": a["preference_val"], "reason": "agent"}
                msgs.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result)})
            if out["applied"]:
                break
        out["latency_s"] = round(time.monotonic() - t0, 3)
        out["transcript"] = msgs
        return out
