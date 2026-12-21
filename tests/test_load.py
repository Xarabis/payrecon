"""Load: far more concurrency than the functional tests, mixed operations."""

import asyncio
import random

from app.seed import fund_customer


async def test_200_parallel_payments_no_overdraft(app, client):
    shop = app.state.shop
    await shop.ensure_customer("cust_load")
    await fund_customer(app, "cust_load", 120_00)
    ids = [(await shop.create_order("cust_load", f"x{i}", 1_00))["id"] for i in range(200)]
    rs = await asyncio.gather(*[client.post(f"/api/orders/{o}/pay", json={"customer_id": "cust_load"}) for o in ids])
    codes = [r.status_code for r in rs]
    assert codes.count(200) == 120 and codes.count(409) == 80
    assert (await client.get("/api/customers/cust_load")).json()["balance_cents"] == 0
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_100_webhook_deliveries_mixed_with_reconciliations_and_payments(app, client):
    """50 top-ups, each delivered twice (100 webhooks) in random order, interleaved with
    5 reconciliations and 40 order payments. Every top-up is credited exactly once and
    the balance never goes negative."""
    shop, op = app.state.shop, app.state.operator
    await shop.ensure_customer("cust_mix")
    topups = []
    for i in range(50):
        t, _ = await shop.create_topup("cust_mix", 2_00)
        p = await op.create_payment(t["id"], 2_00)
        await shop.attach_operator_payment(t["id"], p["id"])
        await op.complete_payment(p["id"], "succeeded", "drop")
        topups.append(p["id"])
    orders = [(await shop.create_order("cust_mix", f"m{i}", 3_00))["id"] for i in range(40)]

    calls = [client.post(f"/mock/operator/webhooks/{pid}/redeliver") for pid in topups * 2]
    calls += [client.post("/api/reconcile") for _ in range(5)]
    calls += [client.post(f"/api/orders/{o}/pay", json={"customer_id": "cust_mix"}) for o in orders]
    random.Random(42).shuffle(calls)
    results = await asyncio.gather(*calls)
    assert all(r.status_code in (200, 409) for r in results), [r.text for r in results if r.status_code not in (200, 409)]

    ledger = (await client.get("/api/customers/cust_mix/ledger?limit=1000")).json()
    credits = [e for e in ledger if e["kind"] == "topup"]
    payments = [e for e in ledger if e["kind"] == "order_payment"]
    assert len(credits) == 50 and len({e["ref_id"] for e in credits}) == 50
    balance = (await client.get("/api/customers/cust_mix")).json()["balance_cents"]
    assert balance == 100_00 - 3_00 * len(payments) >= 0
    assert all(e["balance_after_cents"] >= 0 for e in ledger)
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_loadtest_endpoint(client):
    before = (await client.get("/api/customers/cust_1")).json()
    r = await client.post("/api/demo/loadtest", json={"levels": [1, 10, 50]})
    assert r.status_code == 200, r.text
    rows = r.json()
    assert [x["concurrency"] for x in rows] == [1, 10, 50]
    for x in rows:
        assert x["balance_ok"] and x["errors"] == 0
        assert x["ok"] + x["rejected"] == x["concurrency"]
        assert x["p50_ms"] <= x["p95_ms"] <= x["max_ms"]
    assert rows[2]["ok"] == 25 and rows[2]["rejected"] == 25
    assert (await client.get("/api/customers/cust_1")).json() == before
    assert (await client.post("/api/demo/loadtest", json={"levels": [1000]})).status_code == 400
