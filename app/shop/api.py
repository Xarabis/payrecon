import asyncio
import json
import logging
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt, StrictStr
from sqlalchemy import text

from app.shop.service import Shop, ShopError
from app.signing import verify

log = logging.getLogger("shop.api")
router = APIRouter(prefix="/api", tags=["shop"])

DEMO_CUSTOMER = "cust_1"


def _shop(request: Request) -> Shop:
    return request.app.state.shop


def _err(e: ShopError) -> JSONResponse:
    return JSONResponse({"error": e.code, **e.extra}, status_code=e.status)


class CreateTopup(BaseModel):
    # Strict: true/false, "100", 10.5 and 1e3 are rejected with 422 instead of coerced.
    customer_id: StrictStr = DEMO_CUSTOMER
    amount_cents: StrictInt = Field(gt=0, le=10_000_00)
    order_id: StrictStr | None = None


class PayOrder(BaseModel):
    customer_id: StrictStr = DEMO_CUSTOMER


FAULTS_PURCHASE = ("transient_before_debit", "lost_response_after_debit")


@router.get("/customers/{cid}")
async def get_customer(cid: str, request: Request):
    try:
        return await _shop(request).get_customer(cid)
    except ShopError as e:
        return _err(e)


@router.get("/customers/{cid}/ledger")
async def ledger(cid: str, request: Request, limit: int = 200):
    return await _shop(request).ledger(cid, limit)


@router.post("/topups")
async def create_topup(body: CreateTopup, request: Request):
    """Idempotency-Key header (optional, recommended): one key per checkout attempt.
    A repeat with the same key returns the same top-up (200, `"replayed": true`)."""
    shop = _shop(request)
    key = request.headers.get("Idempotency-Key")
    try:
        topup, created = await shop.create_topup(
            body.customer_id, body.amount_cents, idempotency_key=key, order_id=body.order_id
        )
    except ShopError as e:
        return _err(e)
    if not created and topup["status"] != "pending":
        # Final already (paid or failed): nothing to (re)register at the operator.
        topup["replayed"] = True
        topup["checkout_url"] = None
        return topup
    try:
        # Idempotent at the operator too (merchant_ref = top-up id), so a replay that
        # races the first request, or follows a failed operator call, is safe.
        payment = await request.app.state.operator_client.create_payment(topup["id"], topup["amount_cents"])
    except httpx.HTTPError as exc:
        # The operator may or may not have created the payment. The top-up stays
        # pending: a retry with the same Idempotency-Key registers it again, and if the
        # customer did pay, reconciliation still credits it.
        log.error("operator create_payment failed for %s: %s", topup["id"], exc)
        return JSONResponse({"error": "operator_unavailable", "topup": await shop.get_topup(topup["id"])}, 502)
    topup = await shop.attach_operator_payment(topup["id"], payment["id"])
    topup["replayed"] = not created
    topup["checkout_url"] = f"{payment['checkout_url']}?return_url={quote('/?topup=' + topup['id'], safe='')}"
    return topup


@router.get("/topups")
async def list_topups(request: Request, customer_id: str = DEMO_CUSTOMER):
    return await _shop(request).list_topups(customer_id)


@router.get("/topups/{topup_id}")
async def get_topup(topup_id: str, request: Request):
    try:
        return await _shop(request).get_topup(topup_id)
    except ShopError as e:
        return _err(e)


@router.get("/orders")
async def list_orders(request: Request, customer_id: str = DEMO_CUSTOMER):
    return await _shop(request).list_orders(customer_id)


@router.post("/orders/{order_id}/pay")
async def pay_order(order_id: str, body: PayOrder, request: Request):
    """Idempotency-Key header (optional): a retry with the same key returns the stored
    result of the first successful payment (`"replayed": true`) and never debits twice.

    X-Fault-Inject (operations test only, customers `cust_op_...`):
    `transient_before_debit` -> 503 before anything happens;
    `lost_response_after_debit` -> the payment commits, then the response is replaced
    by 504, as if the network lost it.
    """
    shop = _shop(request)
    key = request.headers.get("Idempotency-Key")
    inject = request.headers.get("X-Fault-Inject")
    if inject is not None:
        if not (request.app.state.settings.allow_fault_injection and body.customer_id.startswith("cust_op_")) \
                or inject not in FAULTS_PURCHASE:
            return JSONResponse({"error": "fault_injection_not_allowed"}, status_code=400)
        if inject == "transient_before_debit":
            return JSONResponse({"error": "transient_failure", "injected": True}, status_code=503)
    try:
        result = await shop.pay_order(order_id, body.customer_id, idempotency_key=key)
    except ShopError as e:
        return _err(e)
    if inject == "lost_response_after_debit" and not result.get("replayed"):
        return JSONResponse({"error": "response_lost", "injected": True}, status_code=504)
    return result


@router.post("/webhooks/operator")
async def operator_webhook(request: Request):
    """Webhook receiver. Signature is checked on the raw body; processing is idempotent,
    so duplicates and late deliveries are acknowledged with 200 and change nothing."""
    body = await request.body()
    shop = _shop(request)
    valid = verify(request.app.state.settings.webhook_secret, body, request.headers.get("X-Signature"))
    event, payment_id, event_type = None, None, None
    try:
        event = json.loads(body)
        payment_id = event["data"]["id"]
        event_type = event["type"]
    except (ValueError, KeyError, TypeError):
        pass

    if not valid:
        result, status = "invalid_signature", 401
    elif event is None or payment_id is None:
        result, status = "malformed", 400
    else:
        d = event["data"]
        result = await shop.apply_operator_status(
            topup_id=d["merchant_ref"], operator_payment_id=d["id"],
            amount_cents=d["amount_cents"], status=d["status"], source="webhook",
        )
        # unknown/mismatch: acknowledge (retrying will not help), log loudly, reconciliation reports it.
        status = 200

    async with shop.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO webhook_events (operator_payment_id, event_type, signature_valid, result, body) "
                "VALUES (:p, :t, :v, :r, :b)"
            ),
            {"p": payment_id, "t": event_type, "v": valid, "r": result, "b": body.decode(errors="replace")[:4000]},
        )
    return JSONResponse({"result": result}, status_code=status)


@router.get("/webhooks/events")
async def webhook_events(request: Request, limit: int = 50):
    async with _shop(request).engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT id, received_at, operator_payment_id, event_type, signature_valid, result "
                    "FROM webhook_events ORDER BY id DESC LIMIT :l"
                ),
                {"l": limit},
            )
        ).mappings().all()
    return [{**r, "received_at": r["received_at"].isoformat()} for r in rows]


@router.post("/reconcile")
async def reconcile(request: Request):
    try:
        return await request.app.state.reconciler.run("manual")
    except httpx.HTTPError as exc:
        return JSONResponse({"error": "operator_unavailable", "detail": str(exc)}, status_code=502)


@router.get("/reconcile/schedule")
async def reconcile_schedule(request: Request):
    return await request.app.state.reconciler.schedule()


@router.get("/reconciliations")
async def reconciliations(request: Request, limit: int = 20):
    return await request.app.state.reconciler.list_runs(limit)


@router.get("/health/invariants")
async def invariants(request: Request):
    res = await _shop(request).check_invariants()
    return JSONResponse(res, status_code=200 if res["ok"] else 500)


class LoadTest(BaseModel):
    levels: list[int] = [1, 10, 25, 50, 100, 200]


@router.post("/demo/loadtest")
async def demo_loadtest(body: LoadTest, request: Request):
    """Concurrent real HTTP payments per level on a fresh customer (cust_1 untouched)."""
    from app.shop.loadtest import MAX_LEVEL, run_loadtest

    if not body.levels or len(body.levels) > 10 or any(not 1 <= n <= MAX_LEVEL for n in body.levels):
        return JSONResponse({"error": "invalid_levels", "max_level": MAX_LEVEL, "max_levels": 10}, 400)
    return await run_loadtest(request.app, body.levels)


@router.post("/demo/race-setup")
async def demo_race_setup(request: Request):
    """Fresh customer with $100 (real top-up + webhook) and two unpaid $80 orders, for
    the concurrent-payment check. Each call makes a new customer; cust_1 is untouched."""
    from app.ids import new_id
    from app.seed import fund_customer

    shop = _shop(request)
    cid = new_id("cust_race")
    await shop.ensure_customer(cid)
    orders = [await shop.create_order(cid, title, 80_00) for title in ("Наушники", "Клавиатура")]
    await fund_customer(request.app, cid, 100_00)
    return {"customer_id": cid, "order_ids": [o["id"] for o in orders],
            "balance_cents": (await shop.get_customer(cid))["balance_cents"]}


@router.post("/demo/lost-webhook")
async def demo_lost_webhook(request: Request):
    """Fresh customer with a $10 top-up confirmed at the operator whose webhook was lost.
    The next reconciliation (scheduled or manual) recovers it; redeliver then shows that
    the late webhook does not change the balance."""
    from app.ids import new_id

    shop, operator = _shop(request), request.app.state.operator
    cid = new_id("cust_demo")
    await shop.ensure_customer(cid)
    topup, _ = await shop.create_topup(cid, 10_00)
    payment = await operator.create_payment(topup["id"], 10_00)
    await shop.attach_operator_payment(topup["id"], payment["id"])
    await operator.complete_payment(payment["id"], "succeeded", "drop")
    return {"customer_id": cid, "topup_id": topup["id"], "operator_payment_id": payment["id"]}


class LoadTestJob(BaseModel):
    preset: str = "quick"


class FaultCheck(BaseModel):
    fault: str = "drop"
    ratio: int = 25
    count: int = 20
    delay_seconds: int = 10


def _job_busy(e) -> JSONResponse:
    return JSONResponse({"error": "job_running", "job_id": e.job_id}, status_code=409)


@router.post("/demo/loadtest/jobs")
async def start_loadtest_job(body: LoadTestJob, request: Request):
    from app.shop.demo_jobs import LOADTEST_PRESETS, JobBusy, start_loadtest

    if body.preset not in LOADTEST_PRESETS:
        return JSONResponse({"error": "invalid_preset", "presets": list(LOADTEST_PRESETS)}, 400)
    try:
        job = start_loadtest(request.app, body.preset)
    except JobBusy as e:
        return _job_busy(e)
    return {"job_id": job["job_id"]}


@router.get("/demo/loadtest/jobs/{job_id}")
async def get_loadtest_job(job_id: str, request: Request):
    job = request.app.state.demo_jobs.get(job_id)
    if job is None or job["kind"] != "loadtest":
        return JSONResponse({"error": "job_not_found"}, 404)
    return job


@router.post("/demo/fault-check")
async def start_fault_check_job(body: FaultCheck, request: Request):
    from app.shop.demo_jobs import JobBusy, start_fault_check

    if body.fault not in ("drop", "delay") or body.ratio not in (0, 25, 50, 100) \
            or not 1 <= body.count <= 100 or not 0 <= body.delay_seconds <= 60:
        return JSONResponse({"error": "invalid_params", "fault": ["drop", "delay"], "ratio": [0, 25, 50, 100],
                             "count": "1..100", "delay_seconds": "0..60"}, 400)
    try:
        job = start_fault_check(request.app, body.fault, body.ratio, body.count, body.delay_seconds)
    except JobBusy as e:
        return _job_busy(e)
    return {"job_id": job["job_id"]}


@router.get("/demo/fault-check/{job_id}")
async def get_fault_check(job_id: str, request: Request):
    job = request.app.state.demo_jobs.get(job_id)
    if job is None or job["kind"] != "fault_check":
        return JSONResponse({"error": "job_not_found"}, 404)
    return job


# ---------- Operations test ----------

class PurchaseFaultsIn(BaseModel):
    transient_before_debit: StrictInt = 0
    lost_response_after_debit: StrictInt = 0


class TopupFaultsIn(BaseModel):
    webhook_lost: StrictInt = 0
    webhook_delay: StrictInt = 0
    delay_seconds: StrictInt = 10
    webhook_duplicate: StrictInt = 0


class FaultsIn(BaseModel):
    purchase: PurchaseFaultsIn = PurchaseFaultsIn()
    topup: TopupFaultsIn = TopupFaultsIn()


class OpTestIn(BaseModel):
    mode: StrictStr
    purchases: StrictInt = 0
    topups: StrictInt = 0
    concurrency: StrictInt = 10
    faults: FaultsIn = FaultsIn()
    initial_balance_cents: StrictInt | None = None
    recovery_timeout_seconds: StrictInt | None = Field(default=None, ge=1, le=600)
    seed: StrictInt = 1
    # Mixed mode only: {"webhook_delay": [2]} gives customer No. 2 that fault for sure.
    fault_pins: dict[StrictStr, list[StrictInt]] = Field(default_factory=dict)


def _server_now() -> str:
    from app.shop.optest import _now

    return _now()


def _optest(request: Request):
    return request.app.state.optest


@router.post("/optest/plan")
async def optest_plan(body: OpTestIn, request: Request):
    plan, reasons = _optest(request).plan(body.model_dump())
    if reasons:
        return JSONResponse({"error": "invalid_plan", "reasons": reasons}, status_code=400)
    return plan


@router.post("/optest/runs")
async def optest_start(body: OpTestIn, request: Request):
    from app.shop.optest import RunBusy

    try:
        run = _optest(request).start(body.model_dump())
    except RunBusy as e:
        return JSONResponse({"error": "run_active", "run_id": e.run_id}, status_code=409)
    except ValueError as e:
        return JSONResponse({"error": "invalid_plan", "reasons": e.args[0]}, status_code=400)
    return {"run_id": run.run_id, "plan": run.plan}


def _run_or_404(request: Request, run_id: str):
    run = _optest(request).get(run_id)
    if run is None:
        return None, JSONResponse({"error": "run_not_found"}, status_code=404)
    return run, None


@router.get("/optest/runs/{run_id}")
async def optest_get(run_id: str, request: Request):
    run, err = _run_or_404(request, run_id)
    return err or run.view()


@router.post("/optest/runs/{run_id}/stop")
async def optest_stop(run_id: str, request: Request):
    """New operations are no longer sent; those already sent are still followed to the end."""
    run, err = _run_or_404(request, run_id)
    if err:
        return err
    if run.status == "running":
        run.stop_requested = True
        run.status = "stopping"
        run.wake()
    return {"run_id": run.run_id, "status": run.status}


@router.get("/optest/runs/{run_id}/events")
async def optest_events(run_id: str, request: Request, after: int = 0, limit: int = 500, wait_ms: int = 0):
    """wait_ms > 0 is a long poll: with nothing after `after`, the answer waits for the first
    new event, a status change or wait_ms (at most 30 s), whichever comes first."""
    from app.shop.optest import EVENTS_PAGE_MAX

    run, err = _run_or_404(request, run_id)
    if err:
        return err
    wait_ms = max(0, min(wait_ms, 30_000))
    if wait_ms and len(run.events) <= max(0, after) and run.finished_at is None:
        changed = run.changed()
        try:
            await asyncio.wait_for(changed.wait(), wait_ms / 1000)
        except asyncio.TimeoutError:
            pass
    limit = max(1, min(limit, EVENTS_PAGE_MAX))
    # seq starts at 1 and events are appended in seq order, so seq N is at index N-1.
    events = run.events[max(0, after): max(0, after) + limit]
    return {"run_id": run.run_id, "events": events, "next_after": events[-1]["seq"] if events else after,
            "has_more": len(run.events) > max(0, after) + len(events),
            "status": run.status, "phase": run.phase, "counters": run.counters(), "summary": run.summary(),
            # Server clock when the response was built: lets a browser estimate its clock offset.
            "server_now": _server_now()}


@router.get("/optest/runs/{run_id}/timeline")
async def optest_timeline(run_id: str, request: Request, max_points: int = 5000):
    """How many runner HTTP requests were in flight (and, for top-ups, how many waited for a
    credit; in mixed mode, how many customers were inside their chain) at each change.
    t_ms counts from sending_started_at."""
    run, err = _run_or_404(request, run_id)
    if err:
        return err
    return run.timeline_view(max(10, min(max_points, 50_000))) | {"server_now": _server_now()}


@router.get("/optest/runs/{run_id}/chains")
async def optest_chains(run_id: str, request: Request, status: str | None = None, ok: bool | None = None,
                        limit: int = 100, offset: int = 0):
    """Mixed mode: one row per customer chain (wallet) with its current step and, at the
    end, its ledger (expected -8000, +6000, -8000) and balance (expected 0)."""
    run, err = _run_or_404(request, run_id)
    if err:
        return err
    items = [run.chain_view(c) for c in run.chains.values()
             if (status is None or c["status"] == status) and (ok is None or c["ok"] is ok)]
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    return {"total": len(items), "items": items[offset: offset + limit]}


@router.get("/optest/runs/{run_id}/ops")
async def optest_ops(run_id: str, request: Request, state: str | None = None, kind: str | None = None,
                     fault: str | None = None, customer_id: str | None = None, chain_id: str | None = None,
                     limit: int = 100, offset: int = 0):
    run, err = _run_or_404(request, run_id)
    if err:
        return err
    items = [o for o in run.ops.values()
             if (state is None or o["state"] == state) and (kind is None or o["kind"] == kind)
             and (fault is None or (o["fault"] or "none") == fault)
             and (customer_id is None or o["customer_id"] == customer_id)
             and (chain_id is None or o["chain_id"] == chain_id)]
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    return {"total": len(items), "items": items[offset: offset + limit]}


@router.post("/demo/reset")
async def demo_reset(request: Request):
    """Wipe all data and seed: cust_1 with $100 (a real top-up through the operator and a
    webhook) and two $80 orders plus a couple of cheaper ones."""
    from app.seed import reset_and_seed

    await reset_and_seed(request.app)
    return {"customer": await _shop(request).get_customer(DEMO_CUSTOMER)}
