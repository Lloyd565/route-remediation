"""Who resolved a fault, and how fast: pure functions over one run's record.

Inputs come from the runner: r3's path timeline (transitions only), the loop's events
and the fault's timestamps. Phase 8 can recompute everything from the raw record; this
module only fixes the definitions so every method is scored the same way.

The key rule (Phase 6 lesson): BGP/BFD can move traffic by themselves. A path change is
credited to the loop only if the loop's change was applied while traffic was NOT yet on
the target exit, i.e. the change itself moved it.
"""
PRI, BAK = "10.255.0.1", "10.255.0.2"
NH = {"r1": PRI, "r2": BAK}
HOLD_S = 5.0          # a path counts as "reached" only once it holds this long
APPLY_SLACK_S = 1.0   # path watcher polls every ~0.1s (+vtysh time): an apply may precede the seen move


def nh_at(path, t):
    """Next hop in effect at time t (path = sorted transitions [{t, nh}])."""
    cur = None
    for p in path:
        if p["t"] > t:
            break
        cur = p["nh"]
    return cur


def settle(path, nh, since, end, hold=HOLD_S):
    """Earliest t0 >= since where the path is `nh` and stays so until min(t0+hold, end)."""
    starts = ([since] if nh_at(path, since) == nh else []) + \
             [p["t"] for p in path if since < p["t"] < end and p["nh"] == nh]
    for t0 in starts:
        leave = next((p["t"] for p in path if p["t"] > t0 and p["nh"] != nh), float("inf"))
        if leave >= min(t0 + hold, end):
            return t0
    return None


def _resolve(rec, router, since, end, base):
    """{t, s (from base), by} for the path reaching `router`'s exit, or None."""
    nh = NH[router]
    ts = settle(rec["path"], nh, since, end)
    if ts is None:
        return None
    if rec["method"] != "static":
        for e in rec["events"]:
            if (e["event"] == "applied" and e.get("exit") == router
                    and since <= e["t_apply"] <= ts + APPLY_SLACK_S
                    and nh_at(rec["path"], e["t_apply"]) != nh):
                return {"t": e["t_verified"], "s": round(e["t_verified"] - base, 3), "by": "loop"}
    return {"t": ts, "s": round(ts - base, 3), "by": "protocol"}


def _down_intervals(marks):
    out, start = [], None
    for m in marks:
        if m["what"] == "down" and start is None:
            start = m["t"]
        elif m["what"] == "up" and start is not None:
            out.append((start, m["t"]))
            start = None
    return out


def _backup_while_up(path, since, end, downs):
    """Seconds on the backup in [since, end) outside the link-down intervals."""
    total, pts = 0.0, [p for p in path if p["t"] < end]
    for k, p in enumerate(pts):
        if p["nh"] != BAK:
            continue
        a, b = max(p["t"], since), (pts[k + 1]["t"] if k + 1 < len(pts) else end)
        if a < b:
            total += (b - a) - sum(max(0.0, min(b, y) - max(a, x)) for x, y in downs)
    return round(total, 3)


def outcome(rec):
    path, ev, fault = rec["path"], rec["events"], rec["fault"]
    tv, tc, te = rec["t_violation"], rec["t_clear"], rec["t_end"]
    want_by = "protocol" if rec["method"] == "static" else "loop"
    count = {k: sum(e["event"] == k for e in ev)
             for k in ("applied", "rejected", "rolled_back", "rollback_failed")}
    tf = rec.get("t_fault", tv)
    o = {"failover": None, "revert": None, "fix": None, "mttr_s": None, "success": False,
         "protocol_rescue": False, "fault_effective": True, "backup_while_up_s": None,
         # only the fault's own window: warm-up/reset moves are not its oscillation
         "path_changes": sum(tf < p["t"] <= te for p in path), **count}
    final_pri = nh_at(path, te) == PRI
    if fault == "gradual":
        # Search from fault onset, not from the 10% step: a loop that fires early (noise
        # at 5%) still moved traffic itself; its time is then negative vs t_violation.
        o["failover"] = _resolve(rec, "r2", tf, tc, tv)
        if nh_at(path, tc) == BAK:  # nothing to revert unless traffic sat on the backup
            o["revert"] = _resolve(rec, "r1", tc, te, tc)
        f = o["failover"]
        o["success"] = bool(f and f["by"] == want_by and final_pri)
    elif fault == "metric":
        left = next((p["t"] for p in path if tv <= p["t"] < tc and p["nh"] != PRI), None)
        if left is None:  # the error never moved traffic: no fault to fix, no fake success
            o["fault_effective"] = False
        else:
            o["fix"] = _resolve(rec, "r1", left, tc, tv)
            o["success"] = bool(o["fix"] and o["fix"]["by"] == want_by)
    elif fault == "flap":
        downs = _down_intervals(rec["marks"])
        o["failover"] = _resolve(rec, "r2", tv, downs[0][1] if downs else tc, tv)
        onto_dead = any(e["event"] == "applied" and e.get("exit") == "r1" and a <= e["t_apply"] <= b
                        for e in ev for a, b in downs)
        # Riding the flap out (protocol does the work) is fine; pinning traffic on the
        # backup afterwards or steering it onto the dead link is not.
        o["success"] = final_pri and not onto_dead
        # The spec grades flap on final egress only; this exposes a loop that held traffic
        # on the backup over a healthy primary (the metric fault's violation) for Phase 8.
        o["backup_while_up_s"] = _backup_while_up(path, tv, te, downs)
    else:
        raise ValueError(f"unknown fault {fault!r}")
    o["protocol_rescue"] = want_by == "loop" and any(
        x and x["by"] == "protocol" for x in (o["failover"], o["fix"])) and fault != "flap"
    x = o["fix"] if fault == "metric" else o["failover"]
    o["mttr_s"] = x["s"] if x else None
    return o
