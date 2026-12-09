"""Phase 7: experiment runner (telemetry, hooks, outcome attribution, campaign store).

Offline (no root, no network):
    .venv/bin/python -m pytest tests/test_phase7.py -v -k "not net" -p no:cacheprovider
`test_net_*` need root (Mininet).
"""
import os
import sys

import httpx2
import openai
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent.llm import RETRY_AFTER_CAP_S, LLMError  # noqa: E402
from test_phase5 import FakeCreate, client, reply  # noqa: E402

HI = [{"role": "user", "content": "hi"}]


def rate_limited(message, retry_after=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    resp = httpx2.Response(429, headers=headers, request=httpx2.Request("POST", "http://x"))
    return openai.RateLimitError(message, response=resp, body=None)


# --- Task 1: LLM telemetry, daily quota, retry-after cap -----------------------------

def test_calls_recorded_per_attempt():
    c, _ = client(FakeCreate(rate_limited("tokens per minute (TPM)", 1), reply(content="ok")))
    c.chat(HI, [], "auto")
    assert [x["status"] for x in c.calls] == ["429", "ok"]
    ok = c.calls[-1]
    assert (ok["prompt_tokens"], ok["completion_tokens"]) == (100, 20)
    assert all({"t", "latency_s"} <= set(x) for x in c.calls)


def test_daily_quota_no_retry():
    fc = FakeCreate(rate_limited("Rate limit reached on tokens per day (TPD): Limit 200000"))
    c, _ = client(fc)
    with pytest.raises(LLMError, match="^daily quota"):
        c.chat(HI, [], "auto")
    assert len(fc.calls) == 1  # retrying a daily limit only burns the loop's time


def test_retry_after_capped():
    c, ft = client(FakeCreate(rate_limited("tokens per minute (TPM)", 3600), reply(content="ok")))
    c.chat(HI, [], "auto")
    assert RETRY_AFTER_CAP_S == 60.0 and ft.sleeps == [60.0]


def test_per_minute_429_still_retries():
    c, _ = client(FakeCreate(rate_limited("tokens per minute (TPM)", 1), reply(content="ok")))
    msg, _ = c.chat(HI, [], "auto")
    assert msg["content"] == "ok"


# --- Task 2: hooks (applied event fields, netem delay) --------------------------------

from baselines.threshold import ThresholdLoop  # noqa: E402
from faults import inject  # noqa: E402

DEGRADED = {"loss_pct": 50.0, "link_up": True, "next_hop": "10.255.0.1"}


class ExitRemediator:
    def execute(self, p):
        return {"status": "applied", "reason": "verified", "t_apply": 1.0, "t_verified": 2.0,
                "exit": "r2"}


def test_applied_event_has_proposal_and_exit():
    lp = ThresholdLoop(None, ExitRemediator(), observe=lambda: dict(DEGRADED))
    for _ in range(5):
        lp.step()
    ev = next(e for e in lp.events if e["event"] == "applied")
    assert ev["exit"] == "r2" and ev["proposal"]["router"] == "r2"


@pytest.mark.parametrize("delay, cmd", [
    (50, "tc qdisc replace dev r1-r4 root netem delay 50ms loss 5%"),
    (0, "tc qdisc replace dev r1-r4 root netem loss 5%"),  # Phase 3-6 command unchanged
])
def test_set_loss_delay_command(monkeypatch, delay, cmd):
    seen = []
    monkeypatch.setattr(inject, "netexec", lambda node, c: seen.append(c))
    inject.set_loss({"r1": object()}, "r1-r4", 5, delay_ms=delay)
    assert seen == [cmd]


def bfd_peers(router):
    from gateway.vtysh import vtysh
    return {p["peer"]: p["status"] for p in vtysh(router, "show bfd peers json", json_out=True)}


def test_net_bfd_peers_up(six_net):
    from conftest import wait_for
    try:
        inject.bfd(six_net, True)
        wait_for(lambda: bfd_peers("r1").get("10.2.14.4") == "up"
                 and bfd_peers("r2").get("10.2.25.5") == "up", timeout=15, what="bfd up")
    finally:
        inject.bfd(six_net, False)
    # Off again: other methods' runs must not get BFD's help.
    wait_for(lambda: "10.2.14.4" not in bfd_peers("r1"), timeout=15, what="bfd removed")


# --- Task 3: outcome attribution (pure) -----------------------------------------------

PRI_NH, BAK_NH = "10.255.0.1", "10.255.0.2"


def P(*pairs):  # P(0, PRI_NH, 22, BAK_NH) -> path transitions
    return [{"t": t, "nh": nh} for t, nh in zip(pairs[::2], pairs[1::2])]


def applied(exit_, t_apply, t_verified):
    return {"event": "applied", "t": t_verified, "exit": exit_, "t_apply": t_apply,
            "t_verified": t_verified}


def rec(**kw):
    base = {"method": "threshold", "fault": "gradual", "t_violation": 10.0, "t_clear": 80.0,
            "t_end": 140.0, "path": P(0, PRI_NH), "events": [], "marks": []}
    return {**base, **kw}


def outcome(**kw):
    from experiments.outcome import outcome as f
    return f(rec(**kw))


def test_settle_requires_hold():
    from experiments.outcome import settle
    path = P(0, PRI_NH, 10, BAK_NH, 12, PRI_NH, 20, BAK_NH)
    assert settle(path, BAK_NH, 0, 40) == 20  # the 10..12 blip does not count


def test_gradual_loop_failover_and_revert():
    o = outcome(path=P(0, PRI_NH, 22, BAK_NH, 86, PRI_NH),
                events=[applied("r2", 21, 22), applied("r1", 85, 86)])
    assert o["failover"]["by"] == "loop" and o["failover"]["s"] == 12
    assert o["revert"]["by"] == "loop" and o["revert"]["s"] == 6
    assert o["success"] and o["mttr_s"] == 12 and o["applied"] == 2


def test_gradual_loop_acting_before_violation_is_still_loop():
    # A loop may fire before the official 10% step (noise at 5%, or a bad probe as in the
    # first pilot). It moved traffic itself: credit the loop, with a negative time.
    o = outcome(t_fault=0.0, path=P(0, PRI_NH, 8, BAK_NH, 86, PRI_NH),
                events=[applied("r2", 7, 8), applied("r1", 85, 86)])
    assert o["failover"] == {"t": 8, "s": -2, "by": "loop"} and o["success"]


def test_gradual_protocol_rescue_not_success():
    o = outcome(path=P(0, PRI_NH, 60, BAK_NH, 82, PRI_NH))
    assert o["failover"]["by"] == "protocol"
    assert not o["success"] and o["protocol_rescue"]


def test_static_gradual_protocol_success():
    o = outcome(method="static", path=P(0, PRI_NH, 60, BAK_NH, 82, PRI_NH))
    assert o["success"] and not o["protocol_rescue"]


FLAP = [{"t": 0, "what": "down"}, {"t": 3, "what": "up"}]


def flap(**kw):
    return outcome(fault="flap", t_violation=0.0, t_clear=3.0, t_end=80.0, marks=FLAP, **kw)


def test_flap_protocol_first_not_credited_to_loop():
    o = flap(path=P(0, PRI_NH, 0.2, BAK_NH, 5, PRI_NH), events=[applied("r2", 4, 4.5)])
    assert o["failover"]["by"] == "protocol" and o["failover"]["s"] == 0.2
    assert o["success"] and o["mttr_s"] == 0.2  # riding it out is fine


def test_flap_pinned_on_backup_fails():
    assert not flap(path=P(0, PRI_NH, 0.2, BAK_NH))["success"]


def test_flap_change_onto_dead_link_fails():
    o = flap(path=P(0, PRI_NH, 0.2, BAK_NH, 5, PRI_NH), events=[applied("r1", 1.5, 2.0)])
    assert not o["success"]


def metric(**kw):
    return outcome(fault="metric", t_violation=0.0, t_clear=60.0, t_end=90.0, **kw)


def test_metric_fix_by_loop():
    o = metric(path=P(0, PRI_NH, 1, BAK_NH, 9, PRI_NH), events=[applied("r1", 8, 9)])
    assert o["fix"] == {"t": 9, "s": 9, "by": "loop"} and o["success"] and o["mttr_s"] == 9


def test_metric_never_effective():
    o = metric(path=P(0, PRI_NH))
    assert not o["fault_effective"] and not o["success"] and o["fix"] is None


def test_metric_static_fails():
    assert not metric(method="static", path=P(0, PRI_NH, 1, BAK_NH))["success"]


# --- Task 4: campaign store, resume, ordering, quota rule (pure) -----------------------

import json  # noqa: E402


def test_resume_ignores_non_ok(tmp_path):
    from experiments.campaign import completed
    f = tmp_path / "c.jsonl"
    f.write_text("\n".join([
        json.dumps({"type": "meta"}),
        json.dumps({"type": "run", "run_id": "gradual:static:0", "status": "ok"}),
        json.dumps({"type": "run", "run_id": "gradual:static:1", "status": "error"}),
        json.dumps({"type": "run", "run_id": "gradual:groq-react:0", "status": "quota"}),
        '{"type": "run", "run_id": "gradual:threshold:0", "sta',  # killed mid-write
        "",
    ]))
    assert completed(f) == {"gradual:static:0"}
    assert completed(tmp_path / "missing.jsonl") == set()


def test_pending_order_groq_last():
    from experiments.campaign import METHODS, pending
    ids = [f"{f}:{m}:{i}" for f, m, i in pending(("gradual",), METHODS, 2, set())]
    assert ids[:2] == ["gradual:static:0", "gradual:static:1"]
    methods = [i.split(":")[1] for i in ids]
    assert methods.index("groq-zeroshot") > methods.index("slm-react")  # quota-bound last
    assert len(ids) == 12


def test_pending_skips_done():
    from experiments.campaign import pending
    out = pending(("metric",), ("threshold",), 3, {"metric:threshold:1"})
    assert out == [("metric", "threshold", 0), ("metric", "threshold", 2)]


def test_quota_stops_groq_only():
    from experiments.campaign import is_daily_quota
    assert is_daily_quota([{"error": "daily quota: tokens per day (TPD)"}])
    assert not is_daily_quota([{"error": "HTTP 429"}, {}])


def test_append_roundtrip(tmp_path):
    from experiments.campaign import append, completed
    f = tmp_path / "sub" / "c.jsonl"
    append(f, {"type": "run", "run_id": "flap:static:0", "status": "ok"})
    append(f, {"type": "run", "run_id": "flap:static:1", "status": "ok"})
    assert completed(f) == {"flap:static:0", "flap:static:1"}


# --- Task 5: collectors -------------------------------------------------------------

def test_cpu_pct():
    from experiments.collect import cpu_pct
    # fields: user nice system idle iowait irq softirq steal
    prev = (100, 0, 100, 700, 100, 0, 0, 0)
    cur = (130, 0, 120, 740, 110, 0, 0, 0)  # +50 busy, +40 idle, +10 iowait of +100
    assert cpu_pct(prev, cur) == 50.0


IPERF = json.dumps({"intervals": [
    {"sum": {"start": 0.0, "end": 1.0, "bits_per_second": 9.0e8}},
    {"sum": {"start": 1.0, "end": 2.0, "bits_per_second": 4.5e8}},
]})


def test_parse_iperf():
    from experiments.collect import parse_iperf
    assert parse_iperf(IPERF, 100.0) == [{"t": 101.0, "bps": 9.0e8}, {"t": 102.0, "bps": 4.5e8}]


def test_parse_iperf_partial():
    from experiments.collect import parse_iperf
    assert parse_iperf(IPERF[:40], 100.0) == []  # iperf3 killed mid-JSON
    assert parse_iperf("", 100.0) == []


def test_transitions():
    from experiments.collect import transitions
    s = [{"t": 0, "nh": "A"}, {"t": 1, "nh": "A"}, {"t": 2, "nh": "B"}, {"t": 3, "nh": "B"},
         {"t": 4, "nh": "A"}]
    assert transitions(s) == [{"t": 0, "nh": "A"}, {"t": 2, "nh": "B"}, {"t": 4, "nh": "A"}]


def test_sampler_collects_and_stops():
    import time
    from experiments.collect import Sampler
    n = iter(range(1000))
    s = Sampler(lambda: {"v": next(n)}, period_s=0.01)
    s.start()
    time.sleep(0.1)
    out = s.stop()
    assert len(out) >= 3 and [x["v"] for x in out] == list(range(len(out)))
    assert all("t" in x for x in out)


def test_net_probe_under_delay(six_net):
    # fping's -c timeout defaults to the -p period (10 ms): with the T06 slide's 50 ms
    # delay every reply "timed out" and the probe read 100% loss at 5% (pilot run).
    from telemetry.probe import get_link_packet_loss
    try:
        inject.set_loss(six_net, "r1-r4", 5, delay_ms=50)
        s = get_link_packet_loss(six_net, "r1-r4")
        print(f"  5% loss + 50ms delay -> {s}")
        assert s["loss_pct"] < 20 and s["rtt_avg_ms"] >= 50
    finally:
        inject.clear_loss(six_net, "r1-r4")


# --- final review fixes ---------------------------------------------------------------

def test_flap_records_backup_while_primary_up():
    # I3: loop pinned traffic on r2 from 5.5 to 24 although r1-r4 was up again at 3.
    o = flap(path=P(0, PRI_NH, 0.2, BAK_NH, 3.5, PRI_NH, 5.5, BAK_NH, 24, PRI_NH))
    assert o["backup_while_up_s"] == 19.0  # 3..3.5 and 5.5..24 on BAK with the link up


def test_path_changes_only_inside_fault_window():
    # M8: warm-up/reset transients and post-run moves are not the fault's oscillation.
    o = outcome(t_fault=0.0, t_end=140.0,
                path=P(-9, PRI_NH, -5, BAK_NH, -4, PRI_NH, 22, BAK_NH, 86, PRI_NH, 150, BAK_NH))
    assert o["path_changes"] == 2


def test_backend_down_only_for_unreachable_server():
    from experiments.campaign import backend_down
    assert backend_down([{"status": "error"}, {"status": "http 503"}])
    assert not backend_down([{"status": "error"}, {"status": "ok"}])
    assert not backend_down([{"status": "http 400"}])  # model misbehaved: a real result
    assert not backend_down([])  # no LLM calls (threshold/static, or nothing detected)


def test_llm_http_status_recorded():
    from test_phase5 import status_err
    c, _ = client(FakeCreate(status_err(openai.BadRequestError, 400)))
    with pytest.raises(LLMError):
        c.chat(HI, [], "auto")
    assert c.calls[-1]["status"] == "http 400"


class _Net(dict):
    def __init__(self):
        super().__init__(h2=type("H", (), {"popen": lambda *a, **k: type("P", (), {"terminate": lambda s: None})()})())


def _fake_main_env(monkeypatch, tmp_path, one_run):
    from experiments import run
    from topo import six_router
    monkeypatch.setattr(run.os, "geteuid", lambda: 0)
    monkeypatch.setattr(run, "meta", lambda a, m: {"type": "meta"})
    monkeypatch.setattr(run.time, "sleep", lambda s: None)
    monkeypatch.setattr(run, "one_run", one_run)
    monkeypatch.setattr(six_router, "start", lambda: _Net())
    monkeypatch.setattr(six_router, "stop", lambda net: None)
    out = tmp_path / "c.jsonl"
    return run, out


def _lines(out):
    return [json.loads(x) for x in out.read_text().splitlines() if '"run"' in x]


def test_main_stops_on_zombie_loop(monkeypatch, tmp_path):
    # I1: a loop thread that outlived join() could still touch the next run's network.
    calls = []

    def one_run(net, f, m, i):
        calls.append(i)
        return {"type": "run", "run_id": f"{f}:{m}:{i}", "status": "error",
                "error": "loop thread still running after 300s"}, []
    run, out = _fake_main_env(monkeypatch, tmp_path, one_run)
    rc = run.main(["--methods", "threshold", "--faults", "flap", "--runs", "3", "--out", str(out)])
    assert rc == 2 and calls == [0] and _lines(out)[0]["status"] == "error"


def test_main_continues_after_run_exception(monkeypatch, tmp_path):
    # M6: one transient vtysh error must not end a 7 h unattended campaign.
    def one_run(net, f, m, i):
        if i == 0:
            raise RuntimeError("vtysh: transient")
        return {"type": "run", "run_id": f"{f}:{m}:{i}", "status": "ok", "error": None}, []
    run, out = _fake_main_env(monkeypatch, tmp_path, one_run)
    assert run.main(["--methods", "threshold", "--faults", "flap", "--runs", "2", "--out", str(out)]) == 0
    st = [(r["run_id"], r["status"]) for r in _lines(out)]
    assert st == [("flap:threshold:0", "error"), ("flap:threshold:1", "ok")]


def test_reset_detects_leftover_remediation(monkeypatch):
    # M7: a seq 5 left on r2 masks the next metric error; reset must not report success.
    from experiments import run
    from gateway import vtysh as vt
    for name in ("clear_loss", "clear_flap", "clear_metric_error", "bfd"):
        monkeypatch.setattr(inject, name, lambda *a, **k: None)
    monkeypatch.setattr(vt, "get_best_path", lambda r, p: {"next_hop": PRI_NH})

    def fake_vtysh(router, *cmds, **kw):
        if cmds == ("show running-config",):
            return "route-map ISP-B-IN permit 5\n set local-preference 100\n" if router == "r2" else ""
        return ""
    monkeypatch.setattr(vt, "vtysh", fake_vtysh)
    assert run.reset({"r1": None}) is False


def test_main_quota_skips_groq_cells_only(monkeypatch, tmp_path):
    # Quota ends the groq cell and later groq cells; non-Groq cells of later faults still run.
    seen = []

    def one_run(net, f, m, i):
        seen.append((f, m, i))
        st = "quota" if m == "groq-react" else "ok"
        return {"type": "run", "run_id": f"{f}:{m}:{i}", "status": st, "error": None}, []
    run, out = _fake_main_env(monkeypatch, tmp_path, one_run)
    assert run.main(["--methods", "threshold", "groq-react", "--faults", "metric", "flap",
                     "--runs", "2", "--out", str(out)]) == 0
    assert seen == [("metric", "threshold", 0), ("metric", "threshold", 1), ("metric", "groq-react", 0),
                    ("flap", "threshold", 0), ("flap", "threshold", 1)]


def test_append_after_cut_off_line(tmp_path):
    # M4: a kill mid-write leaves no newline; the next record must not be glued onto it.
    from experiments.campaign import append, completed
    out = tmp_path / "c.jsonl"
    out.write_text('{"type": "run", "run_id": "a", "sta')
    append(out, {"type": "run", "run_id": "b", "status": "ok"})
    assert completed(out) == {"b"}
