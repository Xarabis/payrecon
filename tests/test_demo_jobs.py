"""Round 3: background demo jobs (staged load test, fault check) and schedule info."""

import asyncio


async def _wait(client, url, timeout=120):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        job = (await client.get(url)).json()
        if job["status"] != "running":
            return job
        assert loop.time() < end, job
        await asyncio.sleep(0.1)


async def _start_fault(client, **body):
    r = await client.post("/api/demo/fault-check", json=body)
    assert r.status_code == 200, r.text
    return await _wait(client, f"/api/demo/fault-check/{r.json()['job_id']}")


async def test_reconcile_schedule(client):
    s = (await client.get("/api/reconcile/schedule")).json()
    assert set(s) == {"interval_seconds", "last_run_at", "last_trigger", "next_run_at"}
    assert s["interval_seconds"] == 0 and s["next_run_at"] is None  # scheduler off in tests
    await client.post("/api/reconcile")
    s = (await client.get("/api/reconcile/schedule")).json()
    assert s["last_trigger"] == "manual" and s["last_run_at"]


async def test_lost_webhook_scenario(client):
    before = (await client.get("/api/customers/cust_1")).json()
    d = (await client.post("/api/demo/lost-webhook")).json()
    assert (await client.get(f"/api/customers/{d['customer_id']}")).json()["balance_cents"] == 0
    assert (await client.get(f"/api/topups/{d['topup_id']}")).json()["status"] == "pending"
    await client.post("/api/reconcile")
    t = (await client.get(f"/api/topups/{d['topup_id']}")).json()
    assert t["credited_via"] == "reconciliation"
    await client.post(f"/mock/operator/webhooks/{d['operator_payment_id']}/redeliver")
    assert (await client.get(f"/api/customers/{d['customer_id']}")).json()["balance_cents"] == 10_00
    assert (await client.get("/api/customers/cust_1")).json() == before


async def test_loadtest_job_quick_and_single_flight(client):
    before = (await client.get("/api/customers/cust_1")).json()
    r = await client.post("/api/demo/loadtest/jobs", json={"preset": "quick"})
    job_id = r.json()["job_id"]
    busy = await client.post("/api/demo/loadtest/jobs", json={"preset": "quick"})
    assert busy.status_code == 409 and busy.json() == {"error": "job_running", "job_id": job_id}
    job = await _wait(client, f"/api/demo/loadtest/jobs/{job_id}")
    assert job["status"] == "done", job
    assert job["levels"] == [1, 5, 10, 25, 50] and job["levels_done"] == 5 and job["current_level"] is None
    for row, n in zip(job["results"], job["levels"]):
        assert row["concurrency"] == row["requests"] == n
        assert row["ok"] == max(1, n // 2) and row["rejected_insufficient_funds"] == n - row["ok"]
        assert row["unexpected_errors"] == 0 and row["balance_ok"]
    assert (await client.get("/api/customers/cust_1")).json() == before
    # Free again after finishing.
    assert (await client.post("/api/demo/loadtest/jobs", json={"preset": "nope"})).status_code == 400


async def test_fault_check_drop_25_percent(client):
    """Exactly 5 of 20 webhooks lost: 15 credited by webhook, 5 recovered, late webhooks change nothing."""
    j = await _start_fault(client, fault="drop", ratio=25, count=20)
    assert j["status"] == "done", j
    assert (j["confirmed"], j["faulted"], j["via_webhook"], j["recovered_by_reconciliation"]) == (20, 5, 15, 5)
    assert j["late_webhooks_after_reconciliation"] == 5
    assert j["balance_changed_by_late"] == 0 and j["duplicates"] == 0 and j["balance_ok"]
    assert j["phase"] == "Готово"


async def test_fault_check_delay_50_percent(client):
    j = await _start_fault(client, fault="delay", ratio=50, count=10, delay_seconds=3)
    assert j["status"] == "done", j
    assert (j["faulted"], j["via_webhook"], j["recovered_by_reconciliation"]) == (5, 5, 5)
    assert j["late_webhooks_after_reconciliation"] == 5
    assert j["balance_changed_by_late"] == 0 and j["duplicates"] == 0 and j["balance_ok"]


async def test_fault_check_edge_ratios(client):
    j0 = await _start_fault(client, fault="drop", ratio=0, count=20)
    assert (j0["faulted"], j0["via_webhook"], j0["recovered_by_reconciliation"]) == (0, 20, 0) and j0["balance_ok"]
    j100 = await _start_fault(client, fault="drop", ratio=100, count=20)
    assert (j100["faulted"], j100["via_webhook"], j100["recovered_by_reconciliation"]) == (20, 0, 20)
    assert j100["balance_changed_by_late"] == 0 and j100["balance_ok"]
    assert (await client.post("/api/demo/fault-check", json={"fault": "drop", "ratio": 33})).status_code == 400


def test_faulted_count_rounding():
    from app.shop.demo_jobs import faulted_count
    assert [faulted_count(20, r) for r in (0, 25, 50, 100)] == [0, 5, 10, 20]
    assert faulted_count(10, 25) == 3  # 2.5 rounds half up
