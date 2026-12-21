import asyncio
import json

from app.signing import sign


async def _new_topup(client, amount=50_00):
    r = await client.post("/api/topups", json={"customer_id": "cust_1", "amount_cents": amount})
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["status"] == "pending" and t["operator_payment_id"] and t["checkout_url"]
    return t


async def _complete(client, t, webhook="deliver", outcome="succeeded", **kw):
    r = await client.post(
        f"/mock/operator/payments/{t['operator_payment_id']}/complete",
        json={"outcome": outcome, "webhook": webhook, **kw},
    )
    assert r.status_code == 200, r.text


async def _balance(client):
    return (await client.get("/api/customers/cust_1")).json()["balance_cents"]


async def test_webhook_credits_without_reconciliation(client):
    t = await _new_topup(client)
    await _complete(client, t, "deliver")
    got = (await client.get(f"/api/topups/{t['id']}")).json()
    assert got["status"] == "succeeded" and got["credited_via"] == "webhook"
    assert await _balance(client) == 150_00


async def test_lost_webhook_is_recovered_and_late_webhook_does_not_double_credit(client):
    t = await _new_topup(client)
    await _complete(client, t, "drop")
    assert (await client.get(f"/api/topups/{t['id']}")).json()["status"] == "pending"
    assert await _balance(client) == 100_00

    run = (await client.post("/api/reconcile")).json()
    assert run["status"] == "ok"
    assert run["recovered"] == [t["id"]]
    got = (await client.get(f"/api/topups/{t['id']}")).json()
    assert got["status"] == "succeeded" and got["credited_via"] == "reconciliation"
    assert await _balance(client) == 150_00

    # The "lost" webhook finally arrives.
    r = await client.post(f"/mock/operator/webhooks/{t['operator_payment_id']}/redeliver")
    assert r.json()["status"] == "delivered"
    assert await _balance(client) == 150_00
    events = (await client.get("/api/webhooks/events")).json()
    assert events[0]["result"] == "already_credited"

    # A second reconciliation finds nothing new.
    assert (await client.post("/api/reconcile")).json()["recovered"] == []
    ledger = (await client.get("/api/customers/cust_1/ledger")).json()
    assert [e["source"] for e in ledger if e["ref_id"] == t["id"]] == ["reconciliation"]
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_delayed_webhook_after_reconciliation(app, client):
    t = await _new_topup(client)
    await _complete(client, t, "delay", delay_seconds=1)
    run = (await client.post("/api/reconcile")).json()
    assert run["recovered"] == [t["id"]]
    await app.state.operator.wait_idle()  # delayed webhook lands now
    deliveries = (await client.get(f"/mock/operator/webhooks?payment_id={t['operator_payment_id']}")).json()
    assert deliveries[0]["status"] == "delivered"
    assert await _balance(client) == 150_00


async def test_webhook_lost_while_shop_is_down(app, client):
    """Operator cannot reach the shop (restart): delivery fails, reconciliation recovers."""
    op = app.state.operator
    good_url = op.shop_webhook_url
    op.shop_webhook_url = "http://127.0.0.1:9/unreachable"
    try:
        t = await _new_topup(client)
        await _complete(client, t, "deliver")
    finally:
        op.shop_webhook_url = good_url
    deliveries = (await client.get(f"/mock/operator/webhooks?payment_id={t['operator_payment_id']}")).json()
    assert deliveries[0]["status"] == "failed"
    assert (await client.post("/api/reconcile")).json()["recovered"] == [t["id"]]
    assert await _balance(client) == 150_00


async def test_duplicate_and_racing_deliveries_credit_once(app, client):
    t = await _new_topup(client)
    await _complete(client, t, "duplicate")
    # Plus webhook redeliveries racing with two reconciliations.
    await asyncio.gather(
        *[client.post(f"/mock/operator/webhooks/{t['operator_payment_id']}/redeliver") for _ in range(10)],
        client.post("/api/reconcile"),
        client.post("/api/reconcile"),
    )
    assert await _balance(client) == 150_00
    ledger = (await client.get("/api/customers/cust_1/ledger")).json()
    assert len([e for e in ledger if e["ref_id"] == t["id"]]) == 1
    assert (await client.get("/api/health/invariants")).json()["ok"]


async def test_failed_payment_is_not_credited(client):
    t = await _new_topup(client)
    await _complete(client, t, "drop", outcome="failed")
    run = (await client.post("/api/reconcile")).json()
    assert run["marked_failed"] == [t["id"]] and run["recovered"] == []
    assert (await client.get(f"/api/topups/{t['id']}")).json()["status"] == "failed"
    assert await _balance(client) == 100_00


async def test_forged_webhook_is_rejected(client, app):
    t = await _new_topup(client)
    body = json.dumps({"id": "evt_x", "type": "payment.succeeded", "data": {
        "id": t["operator_payment_id"], "merchant_ref": t["id"], "amount_cents": 50_00, "status": "succeeded"}}).encode()
    r = await client.post("/api/webhooks/operator", content=body, headers={"X-Signature": sign("wrong", body)})
    assert r.status_code == 401
    assert await _balance(client) == 100_00


async def test_amount_mismatch_is_flagged_not_credited(client, app):
    t = await _new_topup(client)
    body = json.dumps({"id": "evt_x", "type": "payment.succeeded", "data": {
        "id": t["operator_payment_id"], "merchant_ref": t["id"], "amount_cents": 999_00, "status": "succeeded"}}).encode()
    secret = app.state.settings.webhook_secret
    r = await client.post("/api/webhooks/operator", content=body, headers={"X-Signature": sign(secret, body)})
    assert r.json()["result"] == "mismatch"
    assert await _balance(client) == 100_00


async def test_reconciliation_pages_through_many_operations(app, client):
    app.state.reconciler.page_size = 7
    topups = [await _new_topup(client, 1_00) for _ in range(25)]
    for t in topups:
        await _complete(client, t, "drop")
    run = (await client.post("/api/reconcile")).json()
    assert sorted(run["recovered"]) == sorted(t["id"] for t in topups)
    assert await _balance(client) == 125_00
