"""Round 4: operations test (plan, run, stop, events, ops, summary)."""

import asyncio

import pytest


async def _wait(client, run_id, timeout=120):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        r = (await client.get(f"/api/optest/runs/{run_id}")).json()
        if r["status"] in ("done", "stopped", "failed"):
            return r
        assert loop.time() < end, r
        await asyncio.sleep(0.1)


async def _all_events(client, run_id):
    events, after = [], 0
    while True:
        page = (await client.get(f"/api/optest/runs/{run_id}/events?after={after}&limit=300")).json()
        events += page["events"]
        after = page["next_after"]
        if not page["has_more"]:
            return events, page


async def test_plan_counts_are_exact(client):
    r = await client.post("/api/optest/plan", json={
        "mode": "purchases", "purchases": 500, "concurrency": 50,
        "faults": {"purchase": {"transient_before_debit": 20, "lost_response_after_debit": 20}}})
    assert r.status_code == 200, r.text
    assert r.json()["faults"]["purchase"] == {"transient_before_debit": 100, "lost_response_after_debit": 100,
                                              "none": 300}
    r = await client.post("/api/optest/plan", json={
        "mode": "topups", "topups": 7, "concurrency": 7,
        "faults": {"topup": {"webhook_lost": 33, "webhook_delay": 33, "webhook_duplicate": 34}}})
    f = r.json()["faults"]["topup"]
    assert sum(f.values()) == 7 and f["none"] == 0


@pytest.mark.parametrize("body,needle", [
    ({"mode": "purchases", "purchases": 10, "concurrency": 5,
      "faults": {"purchase": {"transient_before_debit": 60, "lost_response_after_debit": 50}}}, "больше 100"),
    ({"mode": "mixed", "purchases": 3753, "topups": 1251, "concurrency": 10}, "максимум 5000"),  # 1251 chains
    ({"mode": "purchases", "purchases": 1000, "concurrency": 501}, "concurrency"),
    ({"mode": "purchases", "purchases": 10, "concurrency": 11}, "больше числа операций"),
    ({"mode": "topups", "topups": 0, "concurrency": 1}, "хотя бы одна"),
    ({"mode": "nope", "purchases": 1}, "mode"),
])
async def test_plan_rejects_with_reason(client, body, needle):
    r = await client.post("/api/optest/plan", json=body)
    assert r.status_code == 400 and r.json()["error"] == "invalid_plan"
    assert any(needle in x for x in r.json()["reasons"]), r.json()
    assert (await client.post("/api/optest/runs", json=body)).status_code == 400


async def test_purchases_with_faults_recover_without_double_charge(client):
    before = (await client.get("/api/customers/cust_1")).json()
    r = await client.post("/api/optest/runs", json={
        "mode": "purchases", "purchases": 60, "concurrency": 20,
        "faults": {"purchase": {"transient_before_debit": 20, "lost_response_after_debit": 20}}})
    assert r.status_code == 200, r.text
    run = await _wait(client, r.json()["run_id"])
    s = run["summary"]
    assert run["status"] == "done", run
    assert (s["done_immediately"], s["recovered"], s["not_recovered"], s["rejected_expected"]) == (36, 24, 0, 0)
    assert s["double_charges"] == 0 and s["balance_ok"] and s["ledger_ok"] and s["balance_cents"] == 0
    assert s["p50_ms"] is not None and s["p50_ms"] <= s["p95_ms"]

    lost = (await client.get(f"/api/optest/runs/{run['run_id']}/ops?fault=lost_response_after_debit")).json()
    assert lost["total"] == 12
    assert all(o["state"] == "done" and o["attempts"] == 2 and "второго списания нет" in o["result"]
               for o in lost["items"])
    events, page = await _all_events(client, run["run_id"])
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    one = [e["state"] for e in events if e["op_id"] == lost["items"][0]["op_id"]]
    assert one == ["sent", "fault", "recovering", "done"]
    assert page["counters"]["done"] == 60 and page["counters"]["not_sent"] == 0
    assert (await client.get("/api/customers/cust_1")).json() == before


async def test_expected_rejections_when_balance_is_short(client):
    r = await client.post("/api/optest/runs", json={
        "mode": "purchases", "purchases": 30, "concurrency": 30, "initial_balance_cents": 10_00})
    assert r.json()["plan"]["expected_rejections"] == 20
    s = (await _wait(client, r.json()["run_id"]))["summary"]
    assert (s["done_immediately"], s["rejected_expected"], s["not_recovered"]) == (10, 20, 0)
    assert s["balance_ok"] and s["ledger_ok"] and s["balance_cents"] == 0


async def test_topups_with_webhook_faults_recover(app, client):
    loop_task = asyncio.create_task(app.state.reconciler.loop(1))  # scheduled reconciliation every 1 s
    try:
        r = await client.post("/api/optest/runs", json={
            "mode": "topups", "topups": 20, "concurrency": 10,
            "faults": {"topup": {"webhook_lost": 25, "webhook_delay": 25, "delay_seconds": 2,
                                 "webhook_duplicate": 25}}})
        assert r.status_code == 200, r.text
        assert r.json()["plan"]["faults"]["topup"] == {"webhook_lost": 5, "webhook_delay": 5,
                                                       "webhook_duplicate": 5, "none": 5}
        run = await _wait(client, r.json()["run_id"])
    finally:
        loop_task.cancel()
    s = run["summary"]
    assert run["status"] == "done", run
    assert s["not_recovered"] == 0 and s["done_immediately"] == 5 and s["recovered"] == 15
    assert s["double_credits"] == 0 and s["balance_ok"] and s["ledger_ok"]
    assert s["balance_cents"] == 20 * 5_00
    assert s["credited_by_reconciliation"] >= 5  # every lost webhook needs the scheduled run
    assert s["credited_by_webhook"] + s["credited_by_reconciliation"] == 20
    lost = (await client.get(f"/api/optest/runs/{run['run_id']}/ops?fault=webhook_lost")).json()["items"]
    assert all(o["credited_via"] == "reconciliation" for o in lost)


async def test_lost_webhook_not_recovered_without_scheduler(client):
    r = await client.post("/api/optest/runs", json={
        "mode": "topups", "topups": 4, "concurrency": 4, "recovery_timeout_seconds": 1,
        "faults": {"topup": {"webhook_lost": 50}}})
    assert r.json()["plan"]["warnings"]
    run = await _wait(client, r.json()["run_id"])
    s = run["summary"]
    assert (s["done_immediately"], s["not_recovered"]) == (2, 2)
    assert s["balance_ok"] and s["ledger_ok"]  # nothing credited twice, nothing invented
    nr = (await client.get(f"/api/optest/runs/{run['run_id']}/ops?state=not_recovered")).json()
    assert nr["total"] == 2 and all(o["fault"] == "webhook_lost" for o in nr["items"])


async def test_stop_finishes_sent_ops_and_sends_no_more(client):
    r = await client.post("/api/optest/runs", json={
        "mode": "mixed", "purchases": 1500, "topups": 500, "concurrency": 5,
        "faults": {"purchase": {"lost_response_after_debit": 10}}})
    run_id = r.json()["run_id"]
    busy = await client.post("/api/optest/runs", json={"mode": "purchases", "purchases": 1, "concurrency": 1})
    assert busy.status_code == 409 and busy.json()["run_id"] == run_id
    # Mixed mode prepares all wallets first; stop once operations are actually flowing.
    while (await client.get(f"/api/optest/runs/{run_id}")).json()["counters"]["sent_total"] < 20:
        await asyncio.sleep(0.05)
    stop = (await client.post(f"/api/optest/runs/{run_id}/stop")).json()
    assert stop["status"] == "stopping"
    run = await _wait(client, run_id)
    c, s = run["counters"], run["summary"]
    assert run["status"] == "stopped"
    assert 0 < c["sent_total"] < 2000 and c["not_sent"] == 2000 - c["sent_total"]
    assert c["sent"] == c["processing"] == c["fault"] == c["recovering"] == 0  # every sent op reached a final state
    assert s["not_recovered"] == 0 and s["balance_ok"] and s["ledger_ok"] and s["double_charges"] == 0
    await asyncio.sleep(0.3)
    assert (await client.get(f"/api/optest/runs/{run_id}")).json()["counters"]["sent_total"] == c["sent_total"]


async def test_slot_is_freed_after_api_response_not_after_webhook(client):
    """concurrency 1, four top-ups whose webhooks are delayed by 2 s. If the slot waited for
    the webhook, sending would take ~8 s; it must finish well before the first webhook."""
    r = await client.post("/api/optest/runs", json={
        "mode": "topups", "topups": 4, "concurrency": 1,
        "faults": {"topup": {"webhook_delay": 100, "delay_seconds": 2}}})
    run = await _wait(client, r.json()["run_id"])
    s = run["summary"]
    assert run["status"] == "done" and s["recovered"] == 4 and s["balance_ok"], run
    assert s["submit_duration_ms"] < 2000, s
    assert s["complete_duration_ms"] >= 2000
    assert s["sending_started_at"] < s["all_submitted_at"] <= s["last_completed_at"]


async def test_durations_reported_for_purchases(client):
    r = await client.post("/api/optest/runs", json={"mode": "purchases", "purchases": 20, "concurrency": 5})
    s = (await _wait(client, r.json()["run_id"]))["summary"]
    assert 0 < s["submit_duration_ms"] <= s["complete_duration_ms"]


async def test_latency_split_with_and_without_faults(client):
    """p50/p95 are also reported separately for operations that hit a failure and those that
    did not: a webhook delayed by 2 s must show up only in the faulty group."""
    r = await client.post("/api/optest/runs", json={
        "mode": "topups", "topups": 10, "concurrency": 10,
        "faults": {"topup": {"webhook_delay": 50, "delay_seconds": 2}}})
    s = (await _wait(client, r.json()["run_id"]))["summary"]
    clean, faulty = s["latency_no_fault"], s["latency_with_fault"]
    assert clean["count"] == 5 and faulty["count"] == 5, s
    assert clean["topup"]["count"] == 5 and clean["purchase"]["count"] == 0 and clean["purchase"]["p50_ms"] is None
    assert faulty["p50_ms"] >= 2000 and faulty["topup"]["p50_ms"] == faulty["p50_ms"]
    assert clean["p95_ms"] < 2000 <= faulty["p50_ms"]
    assert s["p50_ms"] is not None and s["p95_ms"] >= 2000  # the overall numbers still mix both

    r = await client.post("/api/optest/runs", json={
        "mode": "purchases", "purchases": 20, "concurrency": 5,
        "faults": {"purchase": {"transient_before_debit": 25, "lost_response_after_debit": 25}}})
    s = (await _wait(client, r.json()["run_id"]))["summary"]
    assert s["latency_no_fault"]["purchase"]["count"] == 10 and s["latency_with_fault"]["purchase"]["count"] == 10, s


async def test_slot_does_not_wait_for_a_slow_normal_webhook(app, client):
    """No faults, but the shop takes 1 s to process each webhook. With concurrency 1 the
    three top-ups must all be submitted before the first webhook is processed."""
    shop = app.state.shop
    real = shop.apply_operator_status

    async def slow(**kw):
        if kw.get("source") == "webhook":
            await asyncio.sleep(1)
        return await real(**kw)

    shop.apply_operator_status = slow
    try:
        r = await client.post("/api/optest/runs", json={"mode": "topups", "topups": 3, "concurrency": 1})
        s = (await _wait(client, r.json()["run_id"]))["summary"]
    finally:
        shop.apply_operator_status = real
    assert s["done_immediately"] == 3 and s["credited_by_webhook"] == 3 and s["balance_ok"], s
    assert s["submit_duration_ms"] < 1000, s
    assert s["complete_duration_ms"] >= 1000
