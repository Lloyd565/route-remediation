"""The agent's three tools. Output is summarized to the fields a routing decision
needs (token budget), and call() never raises: every failure becomes {"error": ...}
that the model reads and can react to.

apply_local_preference goes through Remediator.execute, so LLM output reaches FRR
only after the same rule-check / verify / rollback as the threshold baseline.
"""
import json
import re

from gateway.remediate import H2_LAN
from gateway.vtysh import get_best_path
from telemetry.probe import get_link_packet_loss

ROUTERS = ("r1", "r2", "r3", "r4", "r5", "r6")
_INTF = re.compile(r"^r[1-6]-r[1-6]$")  # router-to-router links only; also blocks shell junk


def _fn(name, desc, props):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": list(props),
                       "additionalProperties": False}}}


TOOLS = [
    _fn("query_bgp_routes", f"Best BGP path for {H2_LAN} on a router: next hop, local-pref, AS path.",
        {"router_id": {"type": "string", "enum": list(ROUTERS)}}),
    _fn("get_link_packet_loss", "Probe one router-to-router link from its local end: "
        "link state, packet loss %, avg RTT, qdisc drops. Interface names are <self>-<peer>, e.g. r1-r4.",
        {"interface_id": {"type": "string"}}),
    _fn("apply_local_preference", "Set BGP local-preference for a prefix received on an edge "
        "router's WAN session. Checked by a rule-checker, applied atomically, verified, rolled back "
        "on failure. Returns status and reason.",
        {"router_id": {"type": "string"}, "prefix": {"type": "string"},
         "preference_val": {"type": "integer"}}),
]
APPLY_ONLY = [TOOLS[2]]
_ARGS = {t["function"]["name"]: set(t["function"]["parameters"]["properties"]) for t in TOOLS}


class Toolbox:
    def __init__(self, net, remediator, probe=get_link_packet_loss, best_path=get_best_path):
        self.net, self.remediator, self.probe, self.best_path = net, remediator, probe, best_path

    def call(self, name, args_json):
        if name not in _ARGS:
            return {"error": f"unknown tool {name!r}"}
        try:
            args = json.loads(args_json)
        except (TypeError, ValueError):
            return {"error": "arguments are not valid JSON"}
        if not isinstance(args, dict) or set(args) != _ARGS[name]:
            return {"error": f"{name} takes exactly {sorted(_ARGS[name])}"}
        try:
            return getattr(self, name)(**args)
        except Exception as e:  # backend failure is information for the model, not a crash
            return {"error": f"{type(e).__name__}: {e}"[:200]}

    def query_bgp_routes(self, router_id):
        if router_id not in ROUTERS:
            return {"error": f"unknown router {router_id!r}"}
        best = self.best_path(router_id, H2_LAN)
        if best is None:
            return {"error": "no route"}
        return {"router": router_id, "prefix": H2_LAN, **best}

    def get_link_packet_loss(self, interface_id):
        if not isinstance(interface_id, str) or not _INTF.match(interface_id) or (
                self.net is not None
                and interface_id not in self.net[interface_id.split("-")[0]].intfNames()):
            return {"error": f"unknown interface {interface_id!r}"}
        r = self.probe(self.net, interface_id)
        r.pop("peer", None)  # an IP the model has no use for
        return r

    def apply_local_preference(self, router_id, prefix, preference_val):
        # No coercion: "250" goes to the rule-checker as-is and is rejected there.
        res = self.remediator.execute({"router": router_id, "prefix": prefix,
                                       "local_pref": preference_val, "reason": "agent"})
        return {"status": res["status"], "reason": res["reason"]}
