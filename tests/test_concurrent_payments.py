"""Required check: $100 available, two simultaneous $80 payments for different orders.
Exactly one is accepted, the other is rejected for insufficient funds."""

import asyncio

import pytest

from app.seed import reset_and_seed


async def _race(client):
    r1, r2 = await asyncio.gather(
        client.post("/api/orders/ord_headphones/pay", json={"customer_id": "cust_1"}),
        client.post("/api/orders/ord_keyboard/pay", json={"customer_id": "cust_1"}),
    )
    return sorted([r1, r2], key=lambda r: r.status_code)


async def test_two_concurrent_80_dollar_payments_on_100_balance(client):
    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 100_00

    ok, rejected = await _race(client)

    assert ok.status_code == 200, ok.text
    assert ok.json()["balance_cents"] == 20_00
    assert rejected.status_code == 409
    assert rejected.json()["error"] == "insufficient_funds"
    assert rejected.json()["balance_cents"] == 20_00

    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 20_00
    orders = {o["id"]: o["status"] for o in (await client.get("/api/orders")).json()}
    assert sorted([orders["ord_headphones"], orders["ord_keyboard"]]) == ["paid", "unpaid"]

    ledger = (await client.get("/api/customers/cust_1/ledger")).json()
    assert [e["kind"] for e in ledger] == ["order_payment", "topup"]
    assert sum(e["amount_cents"] for e in ledger) == 20_00
    assert (await client.get("/api/health/invariants")).json()["ok"]


@pytest.mark.parametrize("round_", range(20))
async def test_race_is_stable_over_many_rounds(app, client, round_):
    """Same race repeated: a lucky interleaving must not make it pass by chance."""
    await reset_and_seed(app)
    ok, rejected = await _race(client)
    assert (ok.status_code, rejected.status_code) == (200, 409)
    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 20_00


async def test_many_parallel_payments_never_overdraw(app, client):
    """Stress variant: 20 orders of $10 against $100 fired at once -> exactly 10 succeed."""
    shop = app.state.shop
    ids = [(await shop.create_order("cust_1", f"item {i}", 10_00))["id"] for i in range(20)]
    results = await asyncio.gather(
        *[client.post(f"/api/orders/{oid}/pay", json={"customer_id": "cust_1"}) for oid in ids]
    )
    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 10 and codes.count(409) == 10
    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 0
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_same_order_paid_twice_concurrently(client):
    r1, r2 = await asyncio.gather(
        client.post("/api/orders/ord_book/pay", json={"customer_id": "cust_1"}),
        client.post("/api/orders/ord_book/pay", json={"customer_id": "cust_1"}),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]
    assert (await client.get("/api/customers/cust_1")).json()["balance_cents"] == 75_00
