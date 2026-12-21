"""Timing evidence for the operations test: when each runner request left and was answered,
when the database recorded the result, how many requests were in flight, and that slots go
to steps in the order they became ready (FIFO), not batch by batch. Plus fault_pins."""

import asyncio
from datetime import datetime

from tests.test_optest import _all_events, _wait

T = datetime.fromisoformat


async def _ops(client, run_id):
    return (await client.get(f"/api/optest/runs/{run_id}/ops?limit=1000")).json()["items"]


async def test_slots_are_fifo_by_readiness(client):
    """Concurrency 1, three customers: the second step of customer 1 queues behind the first
    steps of customers 2 and 3, which were ready earlier."""
    r = await client.post("/api/optest/runs", json={"mode": "mixed", "purchases": 9, "topups": 3, "concurrency": 1})
    run = await _wait(client, r.json()["run_id"])
    assert run["summary"]["chains_ok"] == 3, run
    events, _ = await _all_events(client, run["run_id"])
    sent = [(e["customer_id"][-4:], e["step"]) for e in events if e["state"] == "sent"
            and e["result"] in ("запрос оплаты отправлен", "заявка на пополнение отправлена")]
    assert sent[:9] == [(c, s) for s in ("pay_first", "pay_second_rejected", "topup") for c in ("0001", "0002", "0003")]


async def test_pinned_delay_one_customer_does_not_hold_the_others(client):
    """30 customers, concurrency 10, customer 2 gets a 2 s webhook delay. Customer 11 starts
    long before customer 2 finishes, most customers finish before it, and customer 2 pays the
    second order only after its credit."""
    r = await client.post("/api/optest/runs", json={
        "mode": "mixed", "purchases": 90, "topups": 30, "concurrency": 10,
        "faults": {"topup": {"delay_seconds": 2}}, "fault_pins": {"webhook_delay": [2]}})
    assert r.status_code == 200, r.text
    run = await _wait(client, r.json()["run_id"])
    s, plan = run["summary"], run["plan"]
    assert plan["faults"]["topup"]["webhook_delay"] == 1 and plan["fault_pins"] == {"webhook_delay": [2]}
    assert s["chains_ok"] == 30 and s["balance_ok"] and s["ledger_ok"], s
    ops = await _ops(client, run["run_id"])
    faulty = [o for o in ops if o["fault"]]
    assert [(o["customer_id"][-4:], o["step"], o["fault"]) for o in faulty] == [("0002", "topup", "webhook_delay")]

    by = {(o["customer_id"][-4:], o["step"]): o for o in ops}
    c2_topup, c2_pay = by[("0002", "topup")], by[("0002", "pay_second")]
    assert (T(c2_topup["db_recorded_at"]) - T(c2_topup["sent_at"])).total_seconds() >= 2
    assert T(c2_pay["sent_at"]) >= T(c2_topup["finished_at"])  # order inside one wallet
    assert T(by[("0011", "pay_first")]["sent_at"]) < T(c2_topup["finished_at"])  # no waiting for the first batch
    done_before = [c for c in {o["customer_id"][-4:] for o in ops} - {"0002"}
                   if T(by[(c, "pay_second")]["finished_at"]) < T(c2_pay["sent_at"])]
    assert len(done_before) >= 25, len(done_before)


async def test_request_times_db_times_and_timeline(client):
    r = await client.post("/api/optest/runs", json={
        "mode": "mixed", "purchases": 60, "topups": 20, "concurrency": 10,
        "faults": {"purchase": {"transient_before_debit": 20}}})
    run = await _wait(client, r.json()["run_id"])
    assert run["summary"]["chains_ok"] == 20, run
    ops = await _ops(client, run["run_id"])
    for o in ops:
        labels = [a["step_request"] for a in o["attempts_log"]]
        if o["kind"] == "topup":
            assert labels == ["create_topup", "operator_complete"], o
        else:
            assert labels and set(labels) == {"pay"}, o
            assert len(labels) == (2 if o["fault"] else 1), o
        for a in o["attempts_log"]:
            assert T(o["sent_at"]) <= T(a["sent_at"]) <= T(a["response_at"]) <= T(o["finished_at"])
        if o["state"] == "done":
            assert o["db_recorded_at"], o
        else:
            assert o["state"] == "rejected" and o["db_recorded_at"] is None, o
        if o["fault"]:
            assert [a["http_status"] for a in o["attempts_log"]] in ([503, 200], [503, 409]), o

    events, _ = await _all_events(client, run["run_id"])
    caused = [e for e in events if e["response_at"]]
    assert caused and all(T(e["request_sent_at"]) <= T(e["response_at"]) <= T(e["ts"]) for e in caused)
    assert all(e["request_sent_at"] is None for e in events if e["state"] == "sent" and e["step"] != "topup"
               and e["result"] == "запрос оплаты отправлен")

    tl = (await client.get(f"/api/optest/runs/{run['run_id']}/timeline")).json()
    page = (await client.get(f"/api/optest/runs/{run['run_id']}/events?after=0&limit=1")).json()
    last_final = max(T(o["finished_at"]) for o in ops)
    assert T(tl["server_now"]) >= last_final and T(page["server_now"]) >= T(tl["server_now"])
    assert page["server_now"].endswith("+00:00") and len(page["server_now"].split(".")[1]) == 12  # µs + offset
    assert tl["concurrency"] == 10 and tl["sending_started_at"] == run["summary"]["sending_started_at"]
    inflight = tl["inflight"]
    assert max(p["n"] for p in inflight) == tl["max_inflight"] == 10 and inflight[-1]["n"] == 0
    assert all(a["t_ms"] <= b["t_ms"] for a, b in zip(inflight, inflight[1:]))
    assert len(inflight) == 2 * sum(len(o["attempts_log"]) for o in ops)
    assert tl["active_chains"][-1]["n"] == 0 and max(p["n"] for p in tl["active_chains"]) == 20
    assert tl["waiting_credit"] and tl["waiting_credit"][-1]["n"] == 0
    thin = (await client.get(f"/api/optest/runs/{run['run_id']}/timeline?max_points=20")).json()
    assert thin["thinned"] and len(thin["inflight"]) <= 20 and max(p["n"] for p in thin["inflight"]) == 10


async def test_fault_pins_validation(client):
    base = {"mode": "mixed", "purchases": 30, "topups": 10, "concurrency": 5}
    r = await client.post("/api/optest/plan", json=base | {"fault_pins": {"webhook_lost": [3, 7]},
                                                           "faults": {"topup": {"webhook_lost": 10}}})
    p = r.json()
    assert r.status_code == 200 and p["faults"]["topup"]["webhook_lost"] == 2 and p["faults"]["topup"]["none"] == 8
    assert any("закреплено 2" in w for w in p["warnings"])
    for pins, text in (({"webhook_delay": [11]}, "от 1 до 10"), ({"webhook_delay": [2], "webhook_lost": [2]}, "уже"),
                       ({"nope": [1]}, "неизвестный")):
        r = await client.post("/api/optest/plan", json=base | {"fault_pins": pins})
        assert r.status_code == 400 and text in " ".join(r.json()["reasons"]), r.json()
    r = await client.post("/api/optest/plan", json={"mode": "purchases", "purchases": 10, "concurrency": 2,
                                                    "fault_pins": {"transient_before_debit": [1]}})
    assert r.status_code == 400 and "только для смешанного" in r.json()["reasons"][0]


async def test_credit_wakes_the_runner_without_waiting_for_the_poll(app, client):
    """A credit (webhook, delayed webhook or reconciliation) marks the top-up done right after
    it commits, not on the next 0.25 s DB poll."""
    loop_task = asyncio.create_task(app.state.reconciler.loop(1))
    try:
        r = await client.post("/api/optest/runs", json={
            "mode": "topups", "topups": 20, "concurrency": 5,
            "faults": {"topup": {"webhook_delay": 20, "delay_seconds": 1, "webhook_lost": 20}}})
        run = await _wait(client, r.json()["run_id"])
    finally:
        loop_task.cancel()
    assert run["summary"]["credited_by_reconciliation"] >= 1 and run["summary"]["not_recovered"] == 0, run
    ops = await _ops(client, run["run_id"])
    waited = [o for o in ops if o["fault"] in ("webhook_delay", "webhook_lost")]
    assert len(waited) == 8
    lags = [(T(o["finished_at"]) - T(o["db_recorded_at"])).total_seconds() for o in ops]
    assert all(lag >= 0 for lag in lags) and max(lags) < 0.1, sorted(lags)[-5:]


async def test_events_long_poll(client):
    """wait_ms holds the request until the next event (or the timeout) instead of answering
    empty right away."""
    r = await client.post("/api/optest/runs", json={
        "mode": "mixed", "purchases": 3, "topups": 1, "concurrency": 1,
        "faults": {"topup": {"delay_seconds": 2}}, "fault_pins": {"webhook_delay": [1]}})
    run_id = r.json()["run_id"]
    loop = asyncio.get_running_loop()
    while True:  # wait for the quiet part: the top-up waits for its delayed webhook
        ops = await _ops(client, run_id)
        if any(o["kind"] == "topup" and o["state"] == "recovering" for o in ops):
            break
        await asyncio.sleep(0.02)
    events, page = await _all_events(client, run_id)
    after = page["next_after"]

    t = loop.time()
    page = (await client.get(f"/api/optest/runs/{run_id}/events?after={after}&wait_ms=300")).json()
    assert page["events"] == [] and 0.25 <= loop.time() - t < 1.5  # nothing new: answered at the timeout

    t = loop.time()
    page = (await client.get(f"/api/optest/runs/{run_id}/events?after={after}&wait_ms=10000")).json()
    elapsed = loop.time() - t
    assert page["events"] and 0.3 < elapsed < 5, elapsed
    first = page["events"][0]
    assert first["step"] == "topup" and first["state"] == "done", first
    assert (T(page["server_now"]) - T(first["ts"])).total_seconds() < 0.2

    run = await _wait(client, run_id)
    t = loop.time()
    page = (await client.get(f"/api/optest/runs/{run_id}/events?after={run['counters']['sent_total'] * 99}"
                             f"&wait_ms=10000")).json()
    assert loop.time() - t < 0.5 and page["status"] == "done"  # finished run: no waiting
