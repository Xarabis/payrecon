"""Mixed mode = several customer chains at once, each on its own wallet:
$100 -> pay A $80 (20 left) -> B $80 rejected -> top up $60 -> wait for the credit -> pay B.
Ends with both orders paid, balance 0, ledger exactly -80, +60, -80."""

import asyncio

from tests.test_optest import _all_events, _wait

EXPECTED = [-8000, 6000, -8000]


async def _chains(client, run_id):
    return (await client.get(f"/api/optest/runs/{run_id}/chains?limit=1000")).json()


async def test_plan_for_chains(client):
    p = (await client.post("/api/optest/plan", json={"mode": "mixed", "purchases": 300, "topups": 100,
                                                     "concurrency": 50})).json()
    assert p["chains"] == 100 and (p["purchases"], p["topups"], p["total"]) == (300, 100, 400)
    assert p["expected_rejections"] == 100 and p["chain"]["expected_ledger_cents"] == EXPECTED
    p = (await client.post("/api/optest/plan", json={"mode": "mixed", "purchases": 10, "topups": 5,
                                                     "concurrency": 5})).json()
    assert p["chains"] == 3 and (p["purchases"], p["topups"]) == (9, 3) and p["warnings"]
    r = await client.post("/api/optest/plan", json={"mode": "mixed", "purchases": 2, "topups": 1, "concurrency": 1})
    assert r.status_code == 400 and "3 покупки и 1 пополнение" in r.json()["reasons"][0]
    r = await client.post("/api/optest/plan", json={"mode": "mixed", "purchases": 30, "topups": 10, "concurrency": 5,
                                                    "faults": {"purchase": {"lost_response_after_debit": 70}}})
    assert r.status_code == 400 and "66%" in r.json()["reasons"][0]


async def test_chains_on_separate_wallets(client):
    before = (await client.get("/api/customers/cust_1")).json()
    r = await client.post("/api/optest/runs", json={"mode": "mixed", "purchases": 30, "topups": 10, "concurrency": 8})
    run = await _wait(client, r.json()["run_id"])
    s = run["summary"]
    assert run["status"] == "done", run
    assert s["wallets_used"] == 10 and s["chains_completed"] == 10 and s["chains_ok"] == 10
    assert s["chains_mismatch"] == 0 and s["rejected_expected"] == 10 and s["not_recovered"] == 0
    assert s["balance_ok"] and s["ledger_ok"] and s["balance_cents"] == 0 and s["double_charges"] == 0
    chains = (await _chains(client, run["run_id"]))["items"]
    assert len({c["customer_id"] for c in chains}) == 10
    assert all(c["customer_id"].startswith("cust_op_") for c in chains)
    assert all(c["ledger_cents"] == EXPECTED and c["balance_cents"] == 0 and c["ok"] for c in chains)
    # Inside a chain the steps go strictly in order.
    events, _ = await _all_events(client, run["run_id"])
    for c in chains:
        steps = [e["step"] for e in events if e["customer_id"] == c["customer_id"] and e["state"] == "sent"]
        assert steps == ["pay_first", "pay_second_rejected", "topup", "pay_second"], steps
    assert all(e["customer_id"] and e["chain_id"] for e in events)
    assert (await client.get("/api/customers/cust_1")).json() == before


async def test_chains_with_faults_and_scheduled_reconciliation(app, client):
    loop_task = asyncio.create_task(app.state.reconciler.loop(1))
    try:
        r = await client.post("/api/optest/runs", json={
            "mode": "mixed", "purchases": 60, "topups": 20, "concurrency": 10,
            "faults": {"purchase": {"transient_before_debit": 20, "lost_response_after_debit": 20},
                       "topup": {"webhook_lost": 25, "webhook_delay": 25, "delay_seconds": 2,
                                 "webhook_duplicate": 25}}})
        assert r.status_code == 200, r.text
        run = await _wait(client, r.json()["run_id"])
    finally:
        loop_task.cancel()
    s = run["summary"]
    assert run["status"] == "done", run
    assert s["chains_ok"] == 20 and s["chains_mismatch"] == 0 and s["not_recovered"] == 0, s
    assert s["double_charges"] == 0 and s["double_credits"] == 0 and s["balance_ok"] and s["ledger_ok"]
    ops = (await client.get(f"/api/optest/runs/{run['run_id']}/ops?limit=1000")).json()["items"]
    lost_resp = [o for o in ops if o["fault"] == "lost_response_after_debit"]
    assert len(lost_resp) == 12 and all(o["step"] in ("pay_first", "pay_second") for o in lost_resp)
    assert all(o["state"] == "done" and "второго списания нет" in o["result"] for o in lost_resp)
    lost_hook = [o for o in ops if o["fault"] == "webhook_lost"]
    assert len(lost_hook) == 5 and all(o["credited_via"] == "reconciliation" for o in lost_hook)
    # A customer whose webhook was lost pays the second order only after the credit.
    for o in lost_hook:
        chain_ops = [x for x in ops if x["customer_id"] == o["customer_id"]]
        second = next(x for x in chain_ops if x["step"] == "pay_second")
        assert second["sent_at"] >= o["finished_at"]


async def test_others_keep_buying_while_one_waits_for_reconciliation(app, client):
    """3 customers, one webhook lost, scheduled reconciliation only after 2 s: the other two
    finish their whole chain while the first one is still waiting."""
    loop_task = asyncio.create_task(app.state.reconciler.loop(2))
    try:
        r = await client.post("/api/optest/runs", json={
            "mode": "mixed", "purchases": 9, "topups": 3, "concurrency": 3,
            "faults": {"topup": {"webhook_lost": 34}}})
        run = await _wait(client, r.json()["run_id"])
    finally:
        loop_task.cancel()
    assert run["summary"]["chains_ok"] == 3, run
    events, _ = await _all_events(client, run["run_id"])
    waiting = next(e["customer_id"] for e in events if e["fault"] == "webhook_lost")
    last_seq = {}
    for e in events:
        last_seq[e["customer_id"]] = e["seq"]
    others = [seq for cid, seq in last_seq.items() if cid != waiting]
    assert len(others) == 2 and max(others) < last_seq[waiting]


async def test_stop_chains(client):
    r = await client.post("/api/optest/runs", json={"mode": "mixed", "purchases": 600, "topups": 200,
                                                    "concurrency": 4})
    run_id = r.json()["run_id"]
    await asyncio.sleep(0.5)
    await client.post(f"/api/optest/runs/{run_id}/stop")
    run = await _wait(client, run_id)
    s, c = run["summary"], run["counters"]
    assert run["status"] == "stopped"
    assert c["sent"] == c["processing"] == c["fault"] == c["recovering"] == 0
    assert 0 < s["wallets_used"] < 200 and s["chains_stopped"] > 0 and s["chains_failed"] == 0
    assert s["chains_mismatch"] == 0 and s["balance_ok"] and s["ledger_ok"] and s["double_charges"] == 0
