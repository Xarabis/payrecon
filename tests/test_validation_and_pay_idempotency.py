"""Round 4: strict top-up validation and Idempotency-Key on order payment."""

import asyncio

import pytest


async def _state(client):
    return (
        (await client.get("/api/customers/cust_1")).json()["balance_cents"],
        len((await client.get("/api/topups?customer_id=cust_1")).json()),
        len((await client.get("/mock/operator/payments?limit=500")).json()["items"]),
    )


@pytest.mark.parametrize("amount", [True, False, "1000", 10.5, 1000.0, 0, -100, None, 10_000_01, [100], {"a": 1}])
async def test_invalid_amount_is_rejected_and_changes_nothing(client, amount):
    before = await _state(client)
    r = await client.post("/api/topups", json={"customer_id": "cust_1", "amount_cents": amount})
    assert r.status_code == 422, (amount, r.text)
    assert r.json()["error"] == "validation_error"
    assert await _state(client) == before


async def test_missing_amount_and_non_object_body(client):
    before = await _state(client)
    assert (await client.post("/api/topups", json={"customer_id": "cust_1"})).status_code == 422
    assert (await client.post("/api/topups", json=[1, 2])).status_code == 422
    assert (await client.post("/api/topups", content=b"not json",
                               headers={"Content-Type": "application/json"})).status_code == 422
    assert await _state(client) == before


async def test_order_id_must_exist_and_belong_to_customer(app, client):
    shop = app.state.shop
    await shop.ensure_customer("cust_other")
    foreign = await shop.create_order("cust_other", "чужой", 10_00)
    before = await _state(client)
    for oid in ("ord_does_not_exist", foreign["id"]):
        r = await client.post("/api/topups", json={"customer_id": "cust_1", "amount_cents": 10_00, "order_id": oid})
        assert r.status_code == 422 and r.json()["error"] == "order_not_found", r.text
    assert await _state(client) == before
    ok = await client.post("/api/topups", json={"customer_id": "cust_1", "amount_cents": 10_00, "order_id": "ord_book"})
    assert ok.status_code == 200 and ok.json()["order_id"] == "ord_book"
    no_order = await client.post("/api/topups", json={"customer_id": "cust_1", "amount_cents": 10_00})
    assert no_order.status_code == 200 and no_order.json()["order_id"] is None


async def test_pay_same_key_debits_once(client):
    h = {"Idempotency-Key": "pay-1"}
    r1 = await client.post("/api/orders/ord_book/pay", json={"customer_id": "cust_1"}, headers=h)
    r2 = await client.post("/api/orders/ord_book/pay", json={"customer_id": "cust_1"}, headers=h)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["replayed"] is False and r2.json()["replayed"] is True
    assert r1.json()["balance_cents"] == r2.json()["balance_cents"] == 75_00
    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 75_00
    other = await client.post("/api/orders/ord_coffee/pay", json={"customer_id": "cust_1"}, headers=h)
    assert other.status_code == 422 and other.json()["error"] == "idempotency_key_reused"


async def test_pay_same_key_concurrently_debits_once(client):
    h = {"Idempotency-Key": "pay-burst"}
    rs = await asyncio.gather(
        *[client.post("/api/orders/ord_book/pay", json={"customer_id": "cust_1"}, headers=h) for _ in range(10)]
    )
    assert {r.status_code for r in rs} == {200}
    assert sum(1 for r in rs if not r.json()["replayed"]) == 1
    ledger = (await client.get("/api/customers/cust_1/ledger")).json()
    assert len([e for e in ledger if e["ref_id"] == "ord_book"]) == 1
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_failed_payment_does_not_consume_key(client):
    h = {"Idempotency-Key": "pay-poor"}
    await client.post("/api/orders/ord_headphones/pay", json={"customer_id": "cust_1"})  # $100 -> $20
    r = await client.post("/api/orders/ord_keyboard/pay", json={"customer_id": "cust_1"}, headers=h)
    assert r.status_code == 409 and r.json()["error"] == "insufficient_funds"
    r = await client.post("/api/orders/ord_keyboard/pay", json={"customer_id": "cust_1"}, headers=h)
    assert r.status_code == 409  # re-evaluated, not replayed


async def test_fault_injection_only_for_optest_customers(client):
    r = await client.post("/api/orders/ord_book/pay", json={"customer_id": "cust_1"},
                          headers={"X-Fault-Inject": "transient_before_debit"})
    assert r.status_code == 400 and r.json()["error"] == "fault_injection_not_allowed"
    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 100_00


async def test_lost_response_then_retry_with_same_key(app, client):
    shop = app.state.shop
    await shop.ensure_customer("cust_op_manual")
    order = await shop.create_order("cust_op_manual", "x", 1_00)
    from app.seed import fund_customer
    await fund_customer(app, "cust_op_manual", 1_00)
    h = {"Idempotency-Key": "k1", "X-Fault-Inject": "lost_response_after_debit"}
    r = await client.post(f"/api/orders/{order['id']}/pay", json={"customer_id": "cust_op_manual"}, headers=h)
    assert r.status_code == 504 and r.json()["error"] == "response_lost"
    assert (await client.get("/api/customers/cust_op_manual")).json()["balance_cents"] == 0  # debit happened
    r = await client.post(f"/api/orders/{order['id']}/pay", json={"customer_id": "cust_op_manual"},
                          headers={"Idempotency-Key": "k1"})
    assert r.status_code == 200 and r.json()["replayed"] is True
    assert (await client.get("/api/customers/cust_op_manual")).json()["balance_cents"] == 0
