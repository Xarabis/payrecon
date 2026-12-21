"""Built-in load test for the reviewer demo: real concurrent HTTP payments.

Each level gets a fresh customer (`cust_lt_...`), so `cust_1` and its orders are never
touched. The customer is funded through the normal top-up flow for exactly half of the
orders, then all orders are paid at once. A correct service accepts exactly the
affordable half, rejects the rest with 409 and never goes below zero.
"""

import asyncio
import math
import time

import httpx
from fastapi import FastAPI
from sqlalchemy import text

from app.ids import new_id
from app.seed import fund_customer

MAX_LEVEL = 500
PRICE_CENTS = 1_00


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, math.ceil(p / 100 * len(s)) - 1)
    return round(s[k], 1)


async def run_level(app: FastAPI, http: httpx.AsyncClient, base_url: str, concurrency: int) -> dict:
    shop = app.state.shop
    customer_id = new_id("cust_lt")
    await shop.ensure_customer(customer_id)
    async with app.state.engine.begin() as conn:
        order_ids = (
            await conn.execute(
                text(
                    "INSERT INTO orders (id, customer_id, title, amount_cents, status) "
                    "SELECT :c || '_o' || g, :c, 'load ' || g, :p, 'unpaid' FROM generate_series(1, :n) g "
                    "RETURNING id"
                ),
                {"c": customer_id, "p": PRICE_CENTS, "n": concurrency},
            )
        ).scalars().all()
    affordable = max(1, concurrency // 2)
    await fund_customer(app, customer_id, affordable * PRICE_CENTS)

    start = asyncio.Event()

    async def pay(order_id: str) -> tuple[str, float]:
        await start.wait()
        t0 = time.perf_counter()
        try:
            r = await http.post(
                f"{base_url}/api/orders/{order_id}/pay", json={"customer_id": customer_id}, timeout=60
            )
            if r.status_code == 200:
                outcome = "ok"
            elif r.status_code == 409 and r.json().get("error") == "insufficient_funds":
                outcome = "insufficient_funds"
            else:
                outcome = f"http_{r.status_code}"
        except (httpx.HTTPError, ValueError) as exc:
            outcome = type(exc).__name__
        return outcome, (time.perf_counter() - t0) * 1000

    tasks = [asyncio.create_task(pay(o)) for o in order_ids]
    await asyncio.sleep(0)  # let every task reach the barrier
    start.set()
    results = await asyncio.gather(*tasks)

    latencies = [ms for _, ms in results]
    ok = sum(1 for c, _ in results if c == "ok")
    rejected = sum(1 for c, _ in results if c == "insufficient_funds")
    errors = len(results) - ok - rejected
    balance = (await shop.get_customer(customer_id))["balance_cents"]
    expected_ok = min(concurrency, affordable)
    return {
        "concurrency": concurrency,
        "requests": len(results),
        "customer_id": customer_id,
        "p50_ms": _pct(latencies, 50),
        "p95_ms": _pct(latencies, 95),
        "max_ms": round(max(latencies), 1),
        "ok": ok,
        "rejected": rejected,
        "errors": errors,
        "rejected_insufficient_funds": rejected,
        "unexpected_errors": errors,
        "expected_ok": expected_ok,
        "balance_cents": balance,
        "balance_ok": balance >= 0 and ok == expected_ok and errors == 0
        and balance == (affordable - ok) * PRICE_CENTS,
    }


async def run_loadtest(app: FastAPI, levels: list[int], on_level_done=None, on_level_start=None) -> list[dict]:
    if app.state.http_injected:  # tests: in-process transport
        http, own = app.state.http, False
    else:
        http = httpx.AsyncClient(limits=httpx.Limits(max_connections=None, max_keepalive_connections=MAX_LEVEL))
        own = True
    base_url = app.state.settings.shop_base_url.rstrip("/")
    results = []
    try:
        for lvl in levels:
            if on_level_start:
                on_level_start(lvl)
            res = await run_level(app, http, base_url, lvl)
            results.append(res)
            if on_level_done:
                on_level_done(res)
        return results
    finally:
        if own:
            await http.aclose()
