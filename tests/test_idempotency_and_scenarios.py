"""Round 2: duplicate-safe top-up creation and the reviewer's step-by-step scenarios."""

import asyncio
import uuid


async def _balance(client, cid="cust_1"):
    return (await client.get(f"/api/customers/{cid}")).json()["balance_cents"]


async def _complete(client, op_id, webhook="deliver", outcome="succeeded"):
    r = await client.post(f"/mock/operator/payments/{op_id}/complete", json={"outcome": outcome, "webhook": webhook})
    assert r.status_code == 200, r.text


# ---------- Idempotency-Key ----------

async def test_same_idempotency_key_returns_same_topup(client):
    key = str(uuid.uuid4())
    body = {"customer_id": "cust_1", "amount_cents": 30_00, "order_id": "ord_headphones"}
    r1 = await client.post("/api/topups", json=body, headers={"Idempotency-Key": key})
    r2 = await client.post("/api/topups", json=body, headers={"Idempotency-Key": key})
    assert r1.status_code == r2.status_code == 200
    t1, t2 = r1.json(), r2.json()
    assert t1["id"] == t2["id"] and t1["operator_payment_id"] == t2["operator_payment_id"]
    assert t1["replayed"] is False and t2["replayed"] is True
    assert t2["order_id"] == "ord_headphones" and t2["checkout_url"]
    topups = (await client.get("/api/topups?customer_id=cust_1")).json()
    assert [t["id"] for t in topups].count(t1["id"]) == 1
    assert len([t for t in topups if t["amount_cents"] == 30_00]) == 1
    assert (await client.get(f"/api/topups/{t1['id']}")).json()["order_id"] == "ord_headphones"


async def test_concurrent_double_click_creates_one_topup(client):
    key = str(uuid.uuid4())
    body = {"customer_id": "cust_1", "amount_cents": 12_00}
    rs = await asyncio.gather(
        *[client.post("/api/topups", json=body, headers={"Idempotency-Key": key}) for _ in range(10)]
    )
    assert {r.status_code for r in rs} == {200}
    assert len({r.json()["id"] for r in rs}) == 1
    assert len({r.json()["operator_payment_id"] for r in rs}) == 1
    ops = (await client.get("/mock/operator/payments")).json()["items"]
    assert len([p for p in ops if p["amount_cents"] == 12_00]) == 1


async def test_key_reused_for_different_amount_is_rejected(client):
    key = str(uuid.uuid4())
    await client.post("/api/topups", json={"amount_cents": 10_00}, headers={"Idempotency-Key": key})
    r = await client.post("/api/topups", json={"amount_cents": 99_00}, headers={"Idempotency-Key": key})
    assert r.status_code == 422 and r.json()["error"] == "idempotency_key_reused"


async def test_different_keys_create_different_topups(client):
    a = (await client.post("/api/topups", json={"amount_cents": 10_00}, headers={"Idempotency-Key": "a"})).json()
    b = (await client.post("/api/topups", json={"amount_cents": 10_00}, headers={"Idempotency-Key": "b"})).json()
    assert a["id"] != b["id"]


async def test_replay_after_credit_does_not_reopen_payment(client):
    key = str(uuid.uuid4())
    t = (await client.post("/api/topups", json={"amount_cents": 10_00}, headers={"Idempotency-Key": key})).json()
    await _complete(client, t["operator_payment_id"])
    again = (await client.post("/api/topups", json={"amount_cents": 10_00}, headers={"Idempotency-Key": key})).json()
    assert again["id"] == t["id"] and again["status"] == "succeeded" and again["checkout_url"] is None
    assert await _balance(client) == 110_00


# ---------- Reviewer scenarios ----------

async def test_three_topups_only_the_confirmed_one_is_credited(client):
    """(a) three top-ups created, the operator confirms one: only that one is credited,
    by webhook, and reconciliation does not touch the two still-pending ones."""
    ts = [(await client.post("/api/topups", json={"amount_cents": a})).json() for a in (10_00, 20_00, 30_00)]
    await _complete(client, ts[1]["operator_payment_id"], "deliver")

    run = (await client.post("/api/reconcile")).json()
    assert run["recovered"] == [] and run["marked_failed"] == []

    states = {t["id"]: (await client.get(f"/api/topups/{t['id']}")).json() for t in ts}
    assert [states[t["id"]]["status"] for t in ts] == ["pending", "succeeded", "pending"]
    assert states[ts[1]["id"]]["credited_via"] == "webhook"
    assert await _balance(client) == 120_00
    ledger = (await client.get("/api/customers/cust_1/ledger")).json()
    assert [e["ref_id"] for e in ledger if e["kind"] == "topup"][0] == ts[1]["id"]
    assert len([e for e in ledger if e["kind"] == "topup"]) == 2  # $100 seed + this one


async def test_three_lost_webhooks_recovered_by_one_reconciliation(client):
    """(b) $100; three top-ups of $10/$20/$30 confirmed but all webhooks lost.
    One reconciliation -> $160 and three ledger entries. Re-reconciliation and late
    webhooks change nothing."""
    assert await _balance(client) == 100_00
    ts = [(await client.post("/api/topups", json={"amount_cents": a})).json() for a in (10_00, 20_00, 30_00)]
    for t in ts:
        await _complete(client, t["operator_payment_id"], "drop")
    assert await _balance(client) == 100_00

    run = (await client.post("/api/reconcile")).json()
    assert sorted(run["recovered"]) == sorted(t["id"] for t in ts)
    assert await _balance(client) == 160_00
    ledger = (await client.get("/api/customers/cust_1/ledger")).json()
    recovered = [e for e in ledger if e["source"] == "reconciliation"]
    assert sorted(e["amount_cents"] for e in recovered) == [10_00, 20_00, 30_00]
    assert len(recovered) == 3

    assert (await client.post("/api/reconcile")).json()["recovered"] == []
    for t in ts:
        r = await client.post(f"/mock/operator/webhooks/{t['operator_payment_id']}/redeliver")
        assert r.json()["status"] == "delivered"
    assert await _balance(client) == 160_00
    assert len((await client.get("/api/customers/cust_1/ledger")).json()) == len(ledger)
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_race_setup_does_not_touch_cust_1(client):
    before_balance = await _balance(client)
    before_orders = (await client.get("/api/orders?customer_id=cust_1")).json()
    s = (await client.post("/api/demo/race-setup")).json()
    assert s["balance_cents"] == 100_00 and len(s["order_ids"]) == 2
    r1, r2 = await asyncio.gather(
        *[client.post(f"/api/orders/{o}/pay", json={"customer_id": s["customer_id"]}) for o in s["order_ids"]]
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]
    assert await _balance(client, s["customer_id"]) == 20_00
    assert await _balance(client) == before_balance
    assert (await client.get("/api/orders?customer_id=cust_1")).json() == before_orders
