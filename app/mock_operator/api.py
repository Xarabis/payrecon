from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app.mock_operator.service import MockOperator, OperatorError

router = APIRouter(prefix="/mock/operator", tags=["mock operator"])


def _op(request: Request) -> MockOperator:
    return request.app.state.operator


def _err(e: OperatorError) -> JSONResponse:
    return JSONResponse({"error": e.code}, status_code=e.status)


class CreatePayment(BaseModel):
    merchant_ref: str
    amount_cents: int


class CompletePayment(BaseModel):
    outcome: str = "succeeded"
    webhook: str = "deliver"  # deliver | drop | delay | duplicate
    delay_seconds: int | None = None
    background: bool = False  # send deliver/duplicate webhooks after answering


@router.post("/payments")
async def create_payment(body: CreatePayment, request: Request):
    try:
        return await _op(request).create_payment(body.merchant_ref, body.amount_cents)
    except OperatorError as e:
        return _err(e)


@router.get("/payments")
async def list_payments(request: Request, after_version: int = 0, limit: int = 100):
    """Pull API used by reconciliation: every change, ordered by a monotonic version."""
    return await _op(request).list_payments(after_version, limit)


@router.get("/payments/{payment_id}")
async def get_payment(payment_id: str, request: Request):
    try:
        return await _op(request).get_payment(payment_id)
    except OperatorError as e:
        return _err(e)


@router.post("/payments/{payment_id}/complete")
async def complete_payment(payment_id: str, body: CompletePayment, request: Request):
    try:
        return await _op(request).complete_payment(
            payment_id, body.outcome, body.webhook, body.delay_seconds, body.background
        )
    except OperatorError as e:
        return _err(e)


@router.post("/webhooks/{payment_id}/redeliver")
async def redeliver(payment_id: str, request: Request):
    try:
        return await _op(request).redeliver(payment_id)
    except OperatorError as e:
        return _err(e)


@router.get("/webhooks")
async def deliveries(request: Request, payment_id: str | None = None):
    return await _op(request).list_deliveries(payment_id)


@router.get("/checkout/{payment_id}", response_class=HTMLResponse)
async def checkout(payment_id: str, request: Request, return_url: str = "/"):
    """Minimal hosted checkout page of the operator."""
    try:
        p = await _op(request).get_payment(payment_id)
    except OperatorError:
        return HTMLResponse("<h1>Платёж не найден</h1>", status_code=404)
    pid = escape(p["id"])
    ret = escape(return_url if return_url.startswith("/") else "/")
    amount = f"${p['amount_cents'] / 100:.2f}"
    if p["status"] != "pending":
        body = f"<p>Платёж уже завершён: <b>{escape(p['status'])}</b></p>"
    else:
        body = f"""
<form id="f">
  <p>Исход:
    <label><input type="radio" name="outcome" value="succeeded" checked> успех</label>
    <label><input type="radio" name="outcome" value="failed"> отказ</label></p>
  <p>Вебхук в магазин:<br>
    <label><input type="radio" name="webhook" value="deliver" checked> доставить сразу</label><br>
    <label><input type="radio" name="webhook" value="delay"> задержать (30 с)</label><br>
    <label><input type="radio" name="webhook" value="drop"> потерять</label><br>
    <label><input type="radio" name="webhook" value="duplicate"> доставить дважды</label></p>
  <button type="submit">Оплатить {amount}</button>
</form>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {{
  e.preventDefault();
  const fd = new FormData(e.target);
  await fetch('/mock/operator/payments/{pid}/complete', {{method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{outcome: fd.get('outcome'), webhook: fd.get('webhook')}})}});
  location.href = '{ret}';
}});
</script>"""
    return HTMLResponse(
        f"""<!doctype html><html lang="ru"><meta charset="utf-8"><title>Mock Pay</title>
<body style="font-family:system-ui;max-width:28rem;margin:3rem auto">
<h1>Mock Pay</h1><p>Платёж <code>{pid}</code> на {amount}</p>{body}</body></html>"""
    )
